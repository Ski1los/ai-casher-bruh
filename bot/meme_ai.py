"""🤖 ИИ-судья мемкоинов (v57): быстрый бесплатный ИИ даёт второе мнение по каждому токену, который уже прошёл
жёсткие проверки снайпера (bot/sniper.py).

Как устроен:
  • Свой «быстрый» порядок ИИ: Groq (≈0.5 с) → Cerebras → Cloudflare → GigaChat → Z.ai → остальные. Ключи — те же, что
    у ИИ-помощника (ничего нового подключать не надо), но очередь отдельная: вопрос в чате не ждёт судью и наоборот.
  • ИИ видит цифры токена (ликвидность, холдеры, разработчик, бандлы, снайперы, умные деньги, импульс, вход+выход по
    Jupiter, оценку правил) и новость, если сделка из новости. Отвечает строго JSON: брать / пропустить, уверенность,
    почему, главный риск, о нём ли новость.
  • Правила главнее ИИ: жёсткий запрет правил ИИ снять не может. ИИ может только запретить (уверенное «пропустить»
    ≥ 75%), немного снизить (−8) или немного поднять (+6) оценку. Порог покупки он не опускает никогда.
  • Проверяет сам себя: по сделкам, где он сказал «брать», считается средний итог; если после 10 таких сделок он в
    минусе — его «брать» больше не добавляет баллов (запрет остаётся: он только уменьшает риск). А токены, которые он
    запретил, бот через час проверяет: правда ли они упали — это видно в /sniper.
  • ИИ не ответил за 12 с или ответил не по формату — сделка решается одними правилами (как до v57).
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .sniper import Sniper

log = logging.getLogger(__name__)

FAST_ORDER = ("groq", "cerebras", "inception", "cloudflare", "gigachat", "zai", "openrouter", "kilo", "nvidia", "gemini",
              "ollama", "deepseek", "yandex", "custom")
TIMEOUT = 12.0
CACHE_SEC = 600
DAY_MAX = 300                 # своих запросов в день (у ИИ-помощника — свой лимит)
VETO_CONF = 75                # «пропустить» с такой уверенностью — запрет
BUY_CONF = 70                 # «брать» с такой уверенностью — +баллы
BONUS, PENALTY = 6, -8
NEAR = 10                     # спрашиваем ИИ, если оценка правил не ниже порога − 10 (ниже — смысла нет)
LEARN_N = 10
SHADOW_SEC = 3600
SHADOW_MAX = 20

SYSTEM = ("Ты — строгий риск-аналитик мемкоинов Solana. Большинство мемкоинов падает до нуля, поэтому лучше пропустить "
          "хорошую сделку, чем купить плохую. Смотри на концентрацию холдеров, разработчика, бандлы, снайперов, "
          "ликвидность против капитализации, соотношение покупок и продаж, не опоздали ли (рост уже случился), "
          "стоимость входа и выхода. Учитывай рынок в целом: при слабом рынке мемкоины падают сильнее. "
          "Прежде чем решить, продумай цепочку: 1) самый сильный довод ЗА; 2) самый сильный довод ПРОТИВ; "
          "3) что должно случиться, чтобы сделка ушла в стоп, и насколько это вероятно; 4) только потом вердикт. "
          "Отвечай только одним JSON без пояснений вне него.")


def new_stats() -> dict:
    """st["ai"] снайпера: итоги сделок по вердикту судьи и проверка запретов через час."""
    return {"buy": [0, 0.0, 0], "skip": [0, 0.0, 0], "veto": [0, 0.0, 0], "calls": 0, "fails": 0, "day": ["", 0],
            "last": "", "by": ""}


def parse_verdict(raw: str) -> dict | None:
    """Ответ ИИ → {"verdict": "buy"|"skip", "conf": 0–100, "why", "risk", "related"} или None (не по формату)."""
    text = (raw or "").strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        return None
    try:
        data = json.loads(text[start:end + 1])
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    v = str(data.get("verdict") or data.get("decision") or "").strip().lower()
    v = {"брать": "buy", "купить": "buy", "пропустить": "skip", "пропуск": "skip", "pass": "skip",
         "avoid": "skip"}.get(v, v)
    if v not in ("buy", "skip"):
        return None
    try:
        x = float(str(data.get("conf", data.get("confidence", 50))).strip().rstrip("%"))
    except ValueError:
        x = 50.0
    conf = int(round(x * 100 if 0 < x < 1 else x))  # прислал 0.8 вместо 80
    rel = data.get("related")
    return {"verdict": v, "conf": max(0, min(100, conf)), "why": str(data.get("why") or "")[:120],
            "risk": str(data.get("risk") or "")[:80], "related": rel if isinstance(rel, bool) else None,
            **{k: str(data[k])[:80] for k in ("pro", "con", "fail") if data.get(k)}}  # цепочка «за / против / как провалится»


def facts(sym: str, f: dict, a: dict | None, rt: float | None, min_score: int) -> dict:
    """Короткая сводка цифр для ИИ: только то, что есть (None не шлём — меньше токенов)."""
    keys = ("liq", "mcap", "vol", "chg5m", "chg1h", "buys_h1", "sells_h1", "age_h", "holders", "top10", "dev", "dev_sold",
            "insider", "bundler", "snipers", "rug", "rugcheck", "lp_locked", "smart", "smart_buys", "kol", "kol_buys",
            "calls", "socials", "src", "cluster", "insider_top", "dev_rc", "twins", "serial", "top10x")
    out = {"symbol": sym}
    for k in keys:
        v = f.get(k)
        if v is not None and v != []:
            out[k] = round(v, 3) if isinstance(v, float) else v
    if rt is not None:
        out["roundtrip_loss"] = round(-rt, 3)
    if a:
        out["rules_score"] = a.get("score")
        out["rules_threshold"] = min_score
        out["rules_plus"] = a.get("plus", [])[:5]
        out["rules_minus"] = a.get("minus", [])[:5]
    return out


class MemeJudge:
    def __init__(self, sn: Sniper) -> None:
        self.sn = sn
        self._client = None
        self._eps_key: tuple = ()
        self.cache: dict[str, tuple[float, dict]] = {}

    @property
    def st(self) -> dict:
        st = self.sn.st
        ai = st.get("ai")
        if not isinstance(ai, dict):
            ai = st["ai"] = new_stats()
        for k, v in new_stats().items():
            ai.setdefault(k, type(v)(v) if isinstance(v, list) else v)
        return ai

    def client(self):
        """Свой клиент с «быстрым» порядком ИИ. Ключи и паузы из-за лимитов — общие с ИИ-помощником."""
        ai = getattr(self.sn.b, "ai", None)
        main = getattr(ai, "client", None)
        if main is None or not getattr(main, "endpoints", None):
            return None
        key = tuple(id(e) for e in main.endpoints)
        if self._client is None or key != self._eps_key:
            from .ai import LLMClient

            def rank(ep) -> int:
                return FAST_ORDER.index(ep.provider) if ep.provider in FAST_ORDER else len(FAST_ORDER)

            cl = LLMClient(sorted(main.endpoints, key=rank), daily_limit=DAY_MAX)
            cl._http = main._http  # одна сессия на всех: меньше памяти и соединений
            cl.patient = False  # лимит у одного ИИ — сразу следующий, а не ждать: сделка не ждёт
            self._client, self._eps_key = cl, key
        return self._client

    @property
    def ready(self) -> bool:
        return self.client() is not None

    def helps(self) -> bool:
        """Добавляет ли «брать» баллы: да, пока по фактам (≥ 10 сделок) это не в минусе."""
        n, total, _w = self.st["buy"]
        return n < LEARN_N or total / n >= 0

    def name(self) -> str:
        cl = self.client()
        if cl is None:
            return ""
        now = time.time()
        ep = next((e for e in cl.endpoints if e.disabled_until <= now), cl.endpoints[0])
        return ep.title

    async def judge(self, mint: str, sym: str, f: dict, a: dict | None, rt: float | None, min_score: int,
                    news: str = "", hint: str = "", now: float | None = None) -> dict | None:
        now = time.time() if now is None else now
        hit = self.cache.get(mint)
        if hit and now - hit[0] < CACHE_SEC and not news:
            return hit[1]
        cl = self.client()
        if cl is None:
            return None
        st = self.st
        day = time.strftime("%Y-%m-%d", time.gmtime(now))
        if st["day"][0] != day:
            st["day"] = [day, 0]
        if st["day"][1] >= DAY_MAX:
            return None
        st["day"][1] += 1
        st["calls"] += 1
        data = facts(sym, f, a, rt, min_score)
        ask = ('Ответ строго: {"pro": "довод за, до 60 символов", "con": "довод против, до 60 символов", '
               '"fail": "как сделка уйдёт в стоп, до 60 символов", "verdict": "buy" или "skip", "conf": 0-100, '
               '"why": "до 90 символов по-русски", "risk": "главный риск, до 60 символов"')
        if news:
            ask += ', "related": true|false — новость именно об этом токене, а не о другом проекте или копии'
        ask += "}"
        user = ("Токен-кандидат (цифры — DexScreener, GMGN, RugCheck, Jupiter; доли — от 0 до 1):\n"
                + json.dumps(data, ensure_ascii=False, separators=(",", ":"))
                + (f"\nНовость: {news[:200]}" if news else "") + (f"\n{hint}" if hint else "")
                + "\nПокупать на 1–6 часов со стопом −25%? " + ask)
        msg = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}]
        t0 = time.monotonic()
        try:
            raw = await asyncio.wait_for(cl.chat(msg, max_tokens=360), TIMEOUT)
        except Exception as e:
            st["fails"] += 1
            log.info("ИИ-судья: %s", str(e)[:160])
            return None
        v = parse_verdict(raw)
        if v is None:
            st["fails"] += 1
            return None
        v["by"] = cl.last_provider or ""
        v["sec"] = round(time.monotonic() - t0, 1)
        st["by"] = v["by"]
        st["last"] = f"{sym}: {'брать' if v['verdict'] == 'buy' else 'пропустить'} {v['conf']}%"
        self.cache = {m: x for m, x in self.cache.items() if now - x[0] < CACHE_SEC}
        self.cache[mint] = (now, v)
        return v

    # --- учёт: помогает ли судья ----------------------------------------------------------------------------

    def book(self, verdict: str | None, pct: float) -> None:
        """Сделка закрыта: в копилку того, что сказал судья перед покупкой."""
        if verdict not in ("buy", "skip"):
            return
        s = self.st[verdict]
        s[0] += 1
        s[1] = round(s[1] + pct, 3)
        s[2] += pct > 0

    def shadow(self, mint: str, sym: str, price: float, now: float) -> None:
        """Судья запретил покупку — через час проверим, правда ли токен упал."""
        sh = self.sn.st.setdefault("ai_shadow", {})
        if mint in sh:
            return
        if len(sh) >= SHADOW_MAX:
            sh.pop(min(sh, key=lambda m: sh[m][0]))
        sh[mint] = [now, price, sym[:16]]

    def shadow_due(self, now: float) -> list[str]:
        return [m for m, x in self.sn.st.get("ai_shadow", {}).items() if now - x[0] >= SHADOW_SEC]

    def shadow_check(self, pairs: dict, now: float) -> None:
        sh = self.sn.st.get("ai_shadow", {})
        for mint in self.shadow_due(now):
            at, price, _sym = sh.pop(mint)
            pair = pairs.get(mint)
            if pair is None or not pair.price_usd or not price:
                if now - at < 3 * SHADOW_SEC:
                    sh[mint] = [at, price, _sym]  # цены пока нет — попробуем позже
                continue
            pct = (pair.price_usd / price - 1) * 100
            s = self.st["veto"]
            s[0] += 1
            s[1] = round(s[1] + pct, 3)
            s[2] += pct < 0  # «угадал» — токен правда упал

    def line(self) -> str:
        """Строка для /sniper."""
        if not self.ready:
            return ("🤖 ИИ-судья: нет ключа ИИ — решают только правила. Бесплатно и без телефона (Groq, 0.5 с): "
                    "/council keys")
        st = self.st
        parts = [f"🤖 ИИ-судья: {self.name()}"]
        if st["by"] and st["by"] != self.name():
            parts[0] += f" (последним отвечал {st['by']})"
        parts.append(f"проверок сегодня {st['day'][1] if st['day'][0] == time.strftime('%Y-%m-%d', time.gmtime()) else 0}")
        n, total, wins = st["buy"]
        if n:
            parts.append(f"сказал «брать»: {n} сделок, в среднем {total / n:+.1f}%, в плюс {wins}/{n}"
                         + ("" if self.helps() else " — баллов больше не даёт"))
        vn, vt, vw = st["veto"]
        if vn:
            parts.append(f"запретил {vn}: через час в среднем {vt / vn:+.1f}%, упали {vw}/{vn}")
        if st["fails"]:
            parts.append(f"не ответил {st['fails']} раз (решали правила)")
        return " · ".join(parts)


__all__ = ["MemeJudge", "parse_verdict", "facts", "new_stats", "VETO_CONF", "BUY_CONF", "BONUS", "PENALTY", "NEAR"]
