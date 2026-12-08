"""Telegram Mini App: приложение внутри бота.

Сервер — тот же aiohttp, что отвечает Render на /health. Отдаёт:
  /app            — само приложение (HTML + CSS + JS без внешних библиотек, сжатые gzip);
  /api/...        — JSON API. Каждый запрос подписан Telegram (initData), подпись проверяется
                    токеном бота, поэтому подделать пользователя нельзя.

Читать данные могут пользователи из ALLOWED_USER_IDS, торговать и менять настройки — только владелец.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import hmac
import html
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import parse_qsl

from aiohttp import web

from . import extras_ui
from .ai import AIError
from .alerts import AlertError, build_alert, parse_alert
from .config import BOUNDS, EDITABLE, RISK_KEYS
from .demo_manager import REASONS, account_label
from .opportunities import PLAN_QUESTION
from .dex import SOL_ADDRESS_RE, DexError, best_pairs, is_address
from .doctor import doctor_dict, run_doctor
from .memetrade import SwapError
from . import feed as feed_mod
from .notify import ACTOR
from .mentors import VIDEOS_PER_DAY
from .solana import WalletError
from .trading import STABLES, OrderPlan, TradeError, human_error

if TYPE_CHECKING:
    from .telegram_bot import ArbitrageBot

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent.parent / "webapp"
INIT_DATA_MAX_AGE = 24 * 3600  # подпись Telegram действует сутки
MARKET_CACHE_SEC = 10
TICKERS_CACHE_SEC = 30
TIMEFRAMES = {"5m", "15m", "1h", "4h", "1d"}
CURVE_POINTS = 150


# ---------------------------------------------------------------------------
# Проверка подписи Telegram
# ---------------------------------------------------------------------------


def check_init_data(init_data: str, token: str, max_age: float = INIT_DATA_MAX_AGE) -> dict | None:
    """Проверяет initData из Telegram.WebApp по алгоритму из документации Telegram.

    Возвращает данные пользователя или None, если подпись не сходится или устарела.
    """
    if not init_data:
        return None
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
    except ValueError:
        return None
    received = pairs.pop("hash", None)
    if not received:
        return None
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received):
        return None
    try:
        auth_date = int(pairs.get("auth_date", "0"))
        user = json.loads(pairs.get("user", "{}"))
    except ValueError:
        return None
    if max_age and time.time() - auth_date > max_age:
        return None
    if not isinstance(user, dict) or not isinstance(user.get("id"), int):
        return None
    return user


def sign_init_data(user: dict, token: str, auth_date: int | None = None) -> str:
    """Подписывает initData так же, как Telegram (для тестов и локального просмотра)."""
    from urllib.parse import urlencode

    pairs = {"auth_date": str(auth_date or int(time.time())), "user": json.dumps(user, separators=(",", ":"))}
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    pairs["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(pairs)


# ---------------------------------------------------------------------------
# Вспомогательное
# ---------------------------------------------------------------------------


_RequestKey = getattr(web, "RequestKey", None)  # aiohttp ≥ 3.12; в старых версиях — обычные строки
VOLATILE = ("server_time", "stats")  # меняются каждую секунду, на ETag не влияют
USER = _RequestKey("user", dict) if _RequestKey else "user"
OWNER = _RequestKey("owner", bool) if _RequestKey else "owner"
PREVIEW = _RequestKey("preview", bool) if _RequestKey else "preview"


class ApiError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _r(x, n=6):
    return None if x is None else round(float(x), n)


def downsample(points: list, limit: int = CURVE_POINTS) -> list:
    if len(points) <= limit:
        return points
    step = len(points) / limit
    out = [points[int(i * step)] for i in range(limit - 1)]
    out.append(points[-1])
    return out


def account_curve(acc) -> list[list[float]]:
    """Кривая капитала демо-счёта: старт и баланс после каждой закрытой сделки."""
    points = [[acc.created_at, acc.start_balance]]
    balance = acc.start_balance
    for t in acc.trades:
        balance += t.profit_usd
        points.append([t.closed_at or t.opened_at, round(balance, 6)])
    if acc.active or len(points) == 1:
        points.append([max(points[-1][0], float(int(time.time()) // 60 * 60)), round(acc.equity, 6)])  # до минуты: ответ не меняется каждую секунду (ETag)
    return downsample(points)


def plan_dict(plan: OrderPlan, trader) -> dict:
    return {
        "id": plan.id, "exchange": plan.exchange, "name": trader.scanner.display_name(plan.exchange),
        "symbol": plan.symbol, "side": plan.side, "type": plan.type,
        "spent": plan.spent, "spent_ccy": plan.spent_ccy, "got": plan.est_got, "got_ccy": plan.got_ccy,
        "price": plan.est_price, "limit_price": plan.price, "fee_pct": plan.fee_rate * 100,
        "usd": plan.usd_value, "warnings": plan.warnings, "source": plan.source,
        "live": trader.state.live, "expires_in": max(0, 300 - (time.time() - plan.created_at)),
        "slippage_pct": trader.settings.max_slippage_percent,
    }


# ---------------------------------------------------------------------------
# Приложение
# ---------------------------------------------------------------------------


class WebApp:
    def __init__(self, bot: ArbitrageBot, token: str, static_dir: Path = STATIC_DIR):
        self.b = bot
        self.token = token
        self.static_dir = static_dir
        dev = os.getenv("WEBAPP_DEV_USER", "").strip()
        self.dev_user = int(dev) if dev.lstrip("-").isdigit() else None  # только для локального просмотра
        self._static: dict[str, tuple[bytes, str]] = {}  # имя → (сжатое gzip, тип); в памяти только сжатое
        self._version = "0"
        self._market_cache: dict[tuple, tuple[float, dict]] = {}
        self._doctor_cache: dict | None = None
        self._tickers_cache: dict[str, tuple[float, list]] = {}
        self._scan_lock = asyncio.Lock()
        self._tasks: set[asyncio.Task] = set()  # фоновые сохранения: держим ссылку, чтобы задачу не съел сборщик
        self._copy_search: asyncio.Task | None = None  # поиск кошельков из приложения (идёт в фоне)
        self._load_static()

    # --- статика ------------------------------------------------------------

    def _load_static(self) -> None:
        types = {".html": "text/html", ".css": "text/css", ".js": "application/javascript",
                 ".svg": "image/svg+xml", ".png": "image/png", ".json": "application/json"}
        digest = hashlib.sha1()
        files = sorted(p for p in self.static_dir.glob("*") if p.is_file()) if self.static_dir.exists() else []
        for p in files:
            digest.update(p.read_bytes())
        self._version = digest.hexdigest()[:10]
        for p in files:
            data = p.read_bytes()
            if p.suffix == ".html":
                data = data.replace(b"{{V}}", self._version.encode())
            ctype = types.get(p.suffix, "application/octet-stream")
            self._static[p.name] = (gzip.compress(data, 9), ctype)

    def _file(self, request: web.Request, name: str, cache: bool) -> web.Response:
        item = self._static.get(name)
        if item is None:
            raise web.HTTPNotFound()
        packed, ctype = item
        headers = {
            "Cache-Control": "public, max-age=31536000, immutable" if cache else "no-cache",
            "X-Content-Type-Options": "nosniff",
            "Vary": "Accept-Encoding",
        }
        if "gzip" in request.headers.get("Accept-Encoding", ""):
            headers["Content-Encoding"] = "gzip"
            return web.Response(body=packed, content_type=ctype, charset="utf-8", headers=headers)
        # браузер без gzip (почти не бывает) — распакуем на лету; несжатую копию (~300 КБ) в памяти не держим
        return web.Response(body=gzip.decompress(packed), content_type=ctype, charset="utf-8", headers=headers)

    async def index(self, request: web.Request) -> web.Response:
        return self._file(request, "index.html", cache=False)

    async def static(self, request: web.Request) -> web.Response:
        return self._file(request, request.match_info["name"], cache=True)

    # --- маршруты -----------------------------------------------------------

    def setup(self, app: web.Application) -> None:
        app.middlewares.append(self._middleware)
        r = app.router
        r.add_get("/app", self.index)
        r.add_get("/app/", self.index)
        r.add_get("/app/s/{name}", self.static)
        routes = {
            ("GET", "/api/overview"): self.overview,
            ("GET", "/api/portfolio"): self.portfolio,
            ("GET", "/api/market"): self.market,
            ("GET", "/api/symbols"): self.symbols,
            ("GET", "/api/orders"): self.orders,
            ("GET", "/api/demo"): self.demo,
            ("POST", "/api/scan"): self.scan,
            ("POST", "/api/plan"): self.plan,
            ("POST", "/api/execute"): self.execute,
            ("POST", "/api/cancel_plan"): self.cancel_plan,
            ("POST", "/api/triangle"): self.triangle,
            ("POST", "/api/cancel"): self.cancel,
            ("POST", "/api/mode"): self.mode,
            ("POST", "/api/auto"): self.auto,
            ("POST", "/api/scalp"): self.scalp,
            ("POST", "/api/stop"): self.stop,
            ("POST", "/api/demo/start"): self.demo_start,
            ("POST", "/api/demo/stop"): self.demo_stop,
            ("POST", "/api/ai"): self.ai,
            ("POST", "/api/set"): self.set_setting,
            ("GET", "/api/phantom"): self.phantom,
            ("POST", "/api/phantom"): self.phantom_set,
            ("GET", "/api/doctor"): self.doctor,
            ("GET", "/api/alerts"): self.alerts,
            ("POST", "/api/alerts"): self.alert_add,
            ("POST", "/api/alerts/delete"): self.alert_delete,
            ("GET", "/api/price"): self.price,
            ("GET", "/api/autostatus"): self.autostatus,
            ("GET", "/api/dex/search"): self.dex_search,
            ("GET", "/api/dex/hot"): self.dex_hot,
            ("GET", "/api/dex/rug"): self.dex_rug,
            ("POST", "/api/radar"): self.radar,
            ("GET", "/api/opps"): self.opps,
            ("POST", "/api/opps/notify"): self.opps_notify,
            ("GET", "/api/copy"): self.copy,
            ("POST", "/api/copy"): self.copy_set,
            ("POST", "/api/meme"): self.meme_set,
            ("GET", "/api/mentors"): self.mentors,
            ("POST", "/api/mentors"): self.mentors_set,
            ("GET", "/api/profit"): self.profit,
            ("POST", "/api/profit"): self.profit_set,
            ("GET", "/api/feed"): self.feed,
            ("GET", "/api/brief"): self.brief,
            ("POST", "/api/clientlog"): self.clientlog,
            ("POST", "/api/notify"): self.notify_set,
            ("GET", "/api/transfers"): self.transfers,
            ("POST", "/api/transfers/check"): self.transfer_check,
            ("POST", "/api/transfers/go"): self.transfer_go,
            ("POST", "/api/transfers/test"): self.transfer_test,
            ("GET", "/api/spread"): self.spread,
            ("POST", "/api/spread"): self.spread_set,
            ("POST", "/api/spread/check"): self.spread_check,
            ("GET", "/api/news"): self.news,
            ("POST", "/api/news"): self.news_set,
        }
        for (method, path), handler in routes.items():
            r.add_route(method, path, self._wrap(handler))

    @web.middleware
    async def _middleware(self, request: web.Request, handler):
        if not request.path.startswith("/api/"):
            return await handler(request)
        init = request.headers.get("X-Telegram-Init-Data", "")
        user = check_init_data(init, self.token)
        request[PREVIEW] = False
        if user is None and self.dev_user is not None and not init:
            user = {"id": self.dev_user, "first_name": "Dev"}
            request[PREVIEW] = True
        if user is None:
            return web.json_response({"error": "Открой приложение из Telegram (подпись не прошла проверку)"}, status=401)
        uid = user["id"]
        if self.b.allowed_ids and uid not in self.b.allowed_ids:
            return web.json_response({"error": "Доступ закрыт. Попроси владельца добавить твой ID в ALLOWED_USER_IDS"},
                                     status=403)
        request[USER] = user
        request[OWNER] = self.b.is_owner(uid)
        token = ACTOR.set(uid)  # 🔔 уведомления остальным: «👤 Вася: …» — видно, кто что сделал в приложении
        try:
            return await handler(request)
        finally:
            ACTOR.reset(token)

    def _wrap(self, handler):
        async def inner(request: web.Request) -> web.Response:
            try:
                data = await handler(request)
            except ApiError as e:
                return web.json_response({"error": str(e)}, status=e.status)
            except TradeError as e:
                return web.json_response({"error": str(e)}, status=400)
            except web.HTTPException:
                raise
            except Exception as e:
                log.exception("Ошибка API %s", request.path)
                return web.json_response({"error": human_error(e)}, status=500)
            body = json.dumps(data, ensure_ascii=False, default=str)
            headers = {"Cache-Control": "no-store"}
            if request.method == "GET":
                # ⚡ ETag: приложение опрашивает сервер каждые 7 с — если ничего не изменилось, отвечаем 304 без тела
                stable = body
                if isinstance(data, dict) and "server_time" in data:
                    stable = json.dumps({k: v for k, v in data.items() if k not in VOLATILE},
                                        ensure_ascii=False, default=str)
                etag = '"' + hashlib.blake2s(stable.encode(), digest_size=10).hexdigest() + '"'
                headers["ETag"] = etag
                if request.headers.get("If-None-Match") == etag:
                    return web.Response(status=304, headers=headers)
            resp = web.Response(text=body, content_type="application/json", headers=headers)
            if len(resp.body or b"") > 1024:
                resp.enable_compression()
            return resp

        return inner

    @staticmethod
    async def _body(request: web.Request) -> dict:
        try:
            data = await request.json()
        except Exception:
            raise ApiError("неверный запрос") from None
        if not isinstance(data, dict):
            raise ApiError("неверный запрос")
        return data

    @staticmethod
    def _owner(request: web.Request) -> None:
        if not request[OWNER]:
            raise ApiError("Это действие доступно только владельцу бота", 403)

    def _changed(self, notify: str | None = None) -> None:
        """После изменения: сохраняем локально сразу, бэкап и сообщение в чат — в фоне, чтобы не тормозить ответ."""
        self.b.save_trading()

        async def later():
            try:
                await self.b._backup_now()
                if notify:
                    await self.b.notify(notify)
            except Exception:
                log.exception("Фоновое сохранение после действия в приложении")

        task = asyncio.get_running_loop().create_task(later())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # --- данные -------------------------------------------------------------

    def _name(self, ex: str) -> str:
        return self.b.scanner.display_name(ex)

    def _scan_dict(self) -> dict | None:
        res = self.b.scanner.last_result
        if res is None:
            return None
        working = set(self.b.trader.working)
        wd_fallback = self.b.settings.demo_withdraw_fee_usd
        from .telegram_bot import withdraw_usd

        cross = []
        for o in res.opportunities[:20]:
            wd, known = withdraw_usd(o, self.b.scanner, wd_fallback)
            d = o.depth
            cross.append({
                "key": "|".join(o.key), "symbol": o.symbol,
                "buy": o.buy.exchange, "buy_name": self._name(o.buy.exchange), "ask": o.buy.ask,
                "sell": o.sell.exchange, "sell_name": self._name(o.sell.exchange), "bid": o.sell.bid,
                "gross": _r(o.gross_percent, 4), "net": _r(o.net_percent, 4),
                "depth_pct": _r(d.profit_percent, 4) if d else None, "depth_usd": _r(d.profit_usd, 4) if d else None,
                "filled": bool(d and d.filled), "depth_error": o.depth_error,
                "withdraw_usd": _r(wd, 4), "withdraw_known": known,
                "after_withdraw_usd": _r(d.profit_usd - wd, 4) if d else None,
                "volume": min(o.buy.volume_usd, o.sell.volume_usd),
            })
        tri = []
        for t in res.triangles[:20]:
            d = t.depth
            tri.append({
                "key": "|".join(t.key), "exchange": t.exchange, "name": self._name(t.exchange),
                "path": t.path, "legs": [{"symbol": leg.symbol, "side": leg.side, "price": leg.price} for leg in t.legs],
                "gross": _r(t.gross_percent, 4), "net": _r(t.net_percent, 4),
                "depth_pct": _r(d.profit_percent, 4) if d else None, "depth_usd": _r(d.profit_usd, 4) if d else None,
                "filled": bool(d and d.filled), "depth_error": t.depth_error,
                "fee_pct": _r(t.legs[0].fee * 100, 4),
                "executable": t.exchange in working,
            })

        def near(n):
            return {"net": _r(n.net_percent, 4), "gross": _r(n.gross_percent, 4), "text": n.text} if n else None

        return {
            "finished_at": res.finished_at, "duration": _r(res.duration_sec, 2),
            "exchanges_ok": [self._name(x) for x in res.exchanges_ok],
            "errors": {self._name(k): v for k, v in res.errors.items()},
            "symbols": res.symbols_compared, "cross": cross, "tri": tri,
            "near_cross": near(res.near_cross), "near_tri": near(res.near_tri),
            "trade_amount": self.b.settings.trade_amount_usd,
        }

    def _demo_dict(self, with_trades: int = 0) -> dict:
        dm = self.b.demo
        accounts = []
        for aid, a in sorted(dm.accounts.items(), key=lambda kv: (kv[1].strategy, kv[1].start_balance)):
            wins = sum(1 for t in a.trades if t.profit_usd > 0)
            top_reject = max(a.rejects.items(), key=lambda kv: kv[1]) if a.rejects else None
            accounts.append({
                "id": aid, "label": account_label(a), "strategy": a.strategy, "active": a.active,
                "start": a.start_balance, "equity": round(a.equity, 6),
                "pct": round((a.equity / a.start_balance - 1) * 100, 4) if a.start_balance else 0,
                "trades": len(a.trades), "wins": wins, "scans": a.scans,
                "location": self._name(a.location) if a.location else None,
                "in_transit": a.open_trade.symbol if a.open_trade else None,
                "top_reject": {"reason": REASONS.get(top_reject[0], top_reject[0]), "count": top_reject[1]} if top_reject else None,
                "best_rejected": a.best_rejected,
                "curve": account_curve(a),
            })
        out = {
            "active": dm.active, "created_at": dm.created_at, "accounts": accounts,
            "total_start": sum(a["start"] for a in accounts), "total_equity": sum(a["equity"] for a in accounts),
            "default_amounts": list(self.b.settings.demo_amounts),
        }
        if with_trades:
            rows = [(t, a) for a in dm.accounts.values() for t in a.trades]
            rows.sort(key=lambda r: r[0].closed_at or r[0].opened_at, reverse=True)
            out["history"] = [{
                "at": t.closed_at or t.opened_at, "account": account_label(a), "strategy": t.strategy,
                "symbol": t.symbol, "route": self._name(t.buy_exchange) if t.strategy == "tri"
                else f"{self._name(t.buy_exchange)} → {self._name(t.sell_exchange)}",
                "profit": round(t.profit_usd, 6), "pct": round(t.profit_percent, 4), "expected": round(t.signal_percent, 4),
                "cost": round(t.cost_usd, 4),
            } for t, a in rows[:with_trades]]
        return out

    def _settings_dict(self) -> dict:
        s = self.b.settings
        return {key: {"value": float(getattr(s, attr)), "desc": desc, "min": BOUNDS.get(key, (0, 0))[0],
                      "max": BOUNDS.get(key, (0, 1e9))[1], "risk": key in RISK_KEYS}
                for key, (attr, desc) in EDITABLE.items()}

    def _trading_dict(self) -> dict:
        t = self.b.trader
        t._roll_day()
        st = t.state
        cached_total = sum(sum(r[3] or 0 for r in rows) for _, rows in t.balance_cache.values())
        return {
            "live": st.live, "auto": st.auto, "paused_reason": st.paused_reason,
            "keys": [{"exchange": n, "name": self._name(n), "status": t.key_status.get(n, "unchecked")} for n in t.creds],
            "key_warnings": t.key_warnings(),
            "auto_status": t.auto_status_dict(),
            "scalp": self.b.scalper.status_dict(),
            "duplicate": self.b.duplicate_running(),
            "working": t.working,
            "today": {"trades": st.day_trades, "pnl": round(st.day_pnl_usd, 6)},
            "limits": {"max_trade": self.b.settings.max_trade_usd, "daily_loss": self.b.settings.daily_loss_usd,
                       "daily_trades": self.b.settings.daily_trades, "auto_min": self.b.settings.auto_min_profit_percent,
                       "slippage": self.b.settings.max_slippage_percent},
            "history": downsample(st.history, 300),
            "cached_total": round(cached_total, 4) if t.balance_cache else None,
            "log": list(reversed(st.log[-50:])),
        }

    async def overview(self, request: web.Request) -> dict:
        st = self.b.stats
        return {
            "user": {"id": request[USER]["id"], "name": request[USER].get("first_name", ""), "owner": request[OWNER]},
            "server_time": time.time(),
            "preview": request[PREVIEW],
            "trading": self._trading_dict(),
            "demo": self._demo_dict(),
            "scan": self._scan_dict(),
            "stats": {"scans": st.scans, "failed": st.failed_scans, "uptime_h": round((time.time() - st.started_at) / 3600, 2),
                      "best_tri": st.best_tri, "best_cross": st.best_cross},
            "exchanges": [{"id": n, "name": self._name(n)} for n in self.b.scanner.exchanges],
            "quote": self.b.settings.quote,
            "settings": self._settings_dict(),
            "ai": self.b.ai.configured,
            "auto_signals": request[USER]["id"] in self.b.subscribers.chats,
            "interval": self.b.settings.scan_interval_sec,
            "copy": self._copy_brief(),
            "mentors": self._mentors_brief(),
            "profit": self._profit_brief(),
            "auto": self._auto_brief(),
            "feed": feed_mod.items(self.b, 12),
            "me": self._me(request[USER]["id"]),
        }

    def _auto_brief(self) -> dict | None:
        """♾ Центр управления на главной: здоровье, движки, итог за сутки."""
        try:
            return self.b.autonomy.brief()
        except Exception as e:
            log.warning("Автомат (кратко): %s", e)
            return None

    def _me(self, uid: int) -> dict:
        from . import notify
        return {"member": uid in notify.everyone(self.b), "muted": uid in getattr(self.b, "muted", set()),
                "quiet": uid in getattr(self.b, "quiet", set()), "quiet_hours": list(notify.QUIET)}

    async def brief(self, request: web.Request) -> dict:
        """🧠 Штурман-ИИ: брифинг из кэша (20 мин); ?force=1 — заново (не чаще раза в минуту)."""
        from . import brief
        cur = getattr(self.b, "_brief", None) or {}
        force = request.query.get("force") == "1" and time.time() - cur.get("at", 0) > 60
        return await brief.make(self.b, force=force)

    async def clientlog(self, request: web.Request) -> dict:
        """Ошибки JavaScript из приложения → в лог Render (не больше 30 в час), чтобы чинить то, что видят люди."""
        now = time.time()
        self._client_errs = [t for t in getattr(self, "_client_errs", []) if now - t < 3600]
        if len(self._client_errs) < 30:
            self._client_errs.append(now)
            body = await self._body(request)
            log.warning("Ошибка в приложении: %s @ %s:%s", str(body.get("msg"))[:300], str(body.get("src"))[-80:],
                        str(body.get("line"))[:10])
        return {"ok": True}

    async def feed(self, request: web.Request) -> dict:
        """📡 Лента событий: всё, что бот сделал сам. ?kind=trade|meme|auto|warn|info"""
        kind = request.query.get("kind") or None
        if kind is not None and kind not in feed_mod.KINDS:
            raise ApiError("неизвестный фильтр ленты")
        return {"items": feed_mod.items(self.b, feed_mod.FEED_MAX, kind),
                "counts": feed_mod.counts(self.b, time.time() - 86400)}

    async def notify_set(self, request: web.Request) -> dict:
        """🔔 Свои уведомления: {muted: bool} / {quiet: bool} — каждый пользователь меняет только себе."""
        from . import notify
        uid = request[USER]["id"]
        if uid not in notify.everyone(self.b):
            raise ApiError("уведомления получают пользователи бота — попроси владельца пригласить тебя", 403)
        body = await self._body(request)
        if "muted" in body:
            notify.set_muted(self.b, uid, bool(body["muted"]))
        if "quiet" in body:
            notify.set_quiet(self.b, uid, bool(body["quiet"]))
            if not body["quiet"]:
                await notify.flush_quiet(self.b, force_uid=uid)
        await self.b.save_extras()
        return {"me": self._me(uid)}

    def _profit_brief(self) -> dict | None:
        try:
            d = self.b.profit.status_dict()
        except Exception as e:
            log.warning("Профит-центр: %s", e)
            return None
        top = [{k: e[k] for k in ("icon", "title", "verdict", "n", "mean", "day_pct", "kind")} for e in d["engines"][:3]]
        p = d["plan"]
        return {"top": top, "count": len(d["engines"]), "guard": d["guard"], "paused": list(d["paused"]),
                "proven": p["proven"], "amount": p["amount"], "d30": p["d30"],
                "auto": self.b.autonomy.on, "auto_real": bool(self.b.autonomy.st["real"])}

    def _mentors_brief(self) -> dict:
        mt = self.b.mentors
        d = mt.status_dict()
        stars = [s["name"] for s in d["sources"] if s["status"] == "star"]
        last = d["videos"][0] if d["videos"] else None
        t = mt.train.status_dict()
        best = next((r for r in t["variants"] if r["active"]), None)
        return {"on": d["on"], "sources": len(d["sources"]), "stars": stars[:3], "gemini": d["gemini"],
                "train": {"ideas": t["ideas"], "best": best["name"] if best else None,
                          "equity": best["equity"] if best else None, "pct": best["pct"] if best else None,
                          "n": best["n"] if best else 0},
                "calls_done": d["calls_done"], "calls_open": d["calls_open"],
                "last": {"author": last["author"], "summary": last["summary"][:160], "view": last["market_view"]}
                if last else None}

    def _copy_brief(self) -> dict:
        """Коротко для главного экрана: полный список — в /api/copy."""
        ct = self.b.copy
        ws = ct.st["wallets"].values()
        stars = [w["name"] for w in ws if w["status"] == "star"]
        last = ct.st["lessons"][-1]["text"] if ct.st["lessons"] else None
        mt = self.b.meme
        return {"on": ct.on, "wallets": len(ct.active()), "stars": stars[:3], "star_count": len(stars),
                "open": len(ct.st["open"]), "summary": ct.summary(), "lesson": last,
                "real": {"configured": mt.configured, "on": mt.on, "positions": len(mt.st["positions"]),
                         "pnl_usd": mt.st["stats"]["pnl_usd"], "sells": mt.st["stats"]["sells"]},
                "demo": {k: v for k, v in mt.demo_dict().items() if k in ("on", "equity_usd", "start_usd", "total_pct")}}

    async def portfolio(self, request: web.Request) -> dict:
        if not self.b.trader.creds:
            return {"total_usd": 0, "exchanges": [], "history": [], "no_keys": True}
        data = await self.b.trader.portfolio()
        data["history"] = downsample(self.b.trader.state.history, 300)
        self.b.save_trading()
        return data

    def _exchange(self, raw: str | None) -> str:
        if not raw:
            return next(iter(self.b.trader.working or self.b.scanner.exchanges), "")
        try:
            return self.b.trader.resolve_exchange(raw)
        except TradeError as e:
            raise ApiError(str(e)) from None

    async def market(self, request: web.Request) -> dict:
        q = request.query
        name = self._exchange(q.get("ex"))
        symbol = (q.get("symbol") or f"BTC/{self.b.settings.quote}").upper()
        tf = q.get("tf") if q.get("tf") in TIMEFRAMES else "15m"
        key = (name, symbol, tf)
        cached = self._market_cache.get(key)
        if cached and time.time() - cached[0] < MARKET_CACHE_SEC:
            return cached[1]
        ex = self.b.scanner.exchanges[name]
        await self.b.scanner._ensure_markets(name, ex)
        if symbol not in (ex.markets or {}):
            raise ApiError(f"на {self._name(name)} нет пары {symbol}")
        candles, ticker = await asyncio.gather(ex.fetch_ohlcv(symbol, tf, limit=120), ex.fetch_ticker(symbol))
        m = self.b.scanner.market(name, symbol)
        data = {
            "exchange": name, "name": self._name(name), "symbol": symbol, "tf": tf,
            "candles": [[c[0], c[1], c[2], c[3], c[4], c[5] or 0] for c in candles if c and c[4] is not None],
            "ticker": {"last": ticker.get("last") or ticker.get("bid") or (candles[-1][4] if candles else None), "bid": ticker.get("bid"), "ask": ticker.get("ask"),
                       "change": ticker.get("percentage"), "high": ticker.get("high"), "low": ticker.get("low"),
                       "volume": ticker.get("quoteVolume")},
            "fee_pct": float(m.get("taker") or 0.001) * 100,
            "min_cost": float(((m.get("limits") or {}).get("cost") or {}).get("min") or 0),
        }
        self._market_cache[key] = (time.time(), data)
        if len(self._market_cache) > 100:
            self._market_cache.pop(next(iter(self._market_cache)))
        return data

    def trim_caches(self, everything: bool = False) -> int:
        """Убирает устаревшие (или все) кэши графиков и списков пар. Возвращает, сколько записей убрано."""
        now = time.time()
        n = 0
        for cache, ttl in ((self._market_cache, MARKET_CACHE_SEC), (self._tickers_cache, TICKERS_CACHE_SEC)):
            for k in [k for k, (at, _) in cache.items() if everything or now - at > ttl]:
                del cache[k]
                n += 1
        if everything and self._doctor_cache is not None:
            self._doctor_cache = None
            n += 1
        return n

    async def symbols(self, request: web.Request) -> dict:
        name = self._exchange(request.query.get("ex"))
        cached = self._tickers_cache.get(name)
        if not cached or time.time() - cached[0] > TICKERS_CACHE_SEC:
            tickers = await self.b.scanner._fetch_spot_tickers(name, self.b.scanner.exchanges[name])
            quote = self.b.settings.quote
            rows = []
            for s, t in tickers.items():
                m = self.b.scanner.market(name, s)
                last = t.get("last") or t.get("bid") or t.get("ask")
                if m.get("quote") != quote or not last or m.get("base") in STABLES:
                    continue
                rows.append([s, last, t.get("percentage"), t.get("quoteVolume") or 0])
            rows.sort(key=lambda r: -(r[3] or 0))
            cached = (time.time(), rows[:400])
            self._tickers_cache[name] = cached
        return {"exchange": name, "symbols": cached[1]}

    async def orders(self, request: web.Request) -> dict:
        t = self.b.trader
        out = []
        for name in t.working:
            try:
                orders = await t.open_orders(name)
            except TradeError as e:
                out.append({"exchange": name, "name": self._name(name), "error": str(e)})
                continue
            out.append({"exchange": name, "name": self._name(name), "orders": [
                {"id": str(o.get("id")), "symbol": o.get("symbol"), "side": o.get("side"), "type": o.get("type"),
                 "price": o.get("price"), "amount": o.get("amount"), "filled": o.get("filled"),
                 "at": (o.get("timestamp") or 0) / 1000} for o in orders]})
        return {"exchanges": out}

    async def demo(self, request: web.Request) -> dict:
        return self._demo_dict(with_trades=100)

    # --- действия -----------------------------------------------------------

    async def scan(self, request: web.Request) -> dict:
        async with self._scan_lock:  # два нажатия подряд = один скан
            last = self.b.scanner.last_result
            if last is None or time.time() - last.finished_at > 5:
                await self.b._scan()
        return {"scan": self._scan_dict()}

    async def plan(self, request: web.Request) -> dict:
        self._owner(request)
        body = await self._body(request)
        t = self.b.trader
        name = self._exchange(body.get("exchange"))
        side = body.get("side")
        if side not in ("buy", "sell"):
            raise ApiError("side: buy или sell")
        coin = str(body.get("coin") or "").upper().split("/")[0]
        amount = str(body.get("amount") or "").strip()
        if not coin or not amount:
            raise ApiError("укажи монету и сумму")
        if body.get("type") == "limit":
            try:
                price = float(str(body.get("price")).replace(",", "."))
            except (TypeError, ValueError):
                raise ApiError("цена должна быть числом") from None
            plan = await t.plan_limit(name, side, coin, amount, price)
        else:
            plan = await t.plan_market(name, side, coin, amount)
        return {"plan": plan_dict(plan, t)}

    # --- 🔁 переводы между биржами (разрешить их можно только в Telegram: два подтверждения) --------------

    def _transfers_dict(self) -> dict:
        tf = self.b.transfers
        st = tf.st
        perms = {n: tf.can_withdraw_key(n) for n in self.b.trader.creds}
        items = [{k: it.get(k) for k in ("at", "coin", "amount", "src", "dst", "network", "fee", "usd", "status", "source")}
                 for it in st["items"][-8:][::-1]]
        return {"allowed": st["allowed"], "auto": st["auto"], "max_usd": st["max_usd"], "day_usd": st["day_usd"],
                "day_sent": round(st["day_sent"], 2), "perms": perms, "items": items,
                "exchanges": [{"id": n, "name": self._name(n)} for n in self.b.trader.creds]}

    async def transfers(self, request: web.Request) -> dict:
        return self._transfers_dict()

    async def transfer_check(self, request: web.Request) -> dict:
        self._owner(request)
        body = await self._body(request)
        coin = str(body.get("coin") or "").upper().strip()
        if not re.fullmatch(r"[A-Z0-9]{1,15}", coin):
            raise ApiError("укажи монету, например USDT")
        raw = str(body.get("amount") or "").strip().replace(",", ".")
        if raw.lower() in ("all", "всё", "все", "max"):
            amount: float | str = "all"
        else:
            try:
                amount = float(raw)
            except ValueError:
                raise ApiError("сумма — число или «all»") from None
            if not 0 < amount < 1e12:
                raise ApiError("сумма должна быть больше 0")
        src = self._exchange(body.get("src"))
        dst = self._exchange(body.get("dst")) if body.get("dst") else None
        tf = self.b.transfers
        plan = await tf.analyze(coin, amount, src, dst)
        if plan.ok:
            tf.keep(plan)
        return {"plan": plan.as_dict(self._name)}

    async def transfer_test(self, request: web.Request) -> dict:
        """🧪 Проверка вывода в обе стороны без перевода денег."""
        self._owner(request)
        body = await self._body(request)
        coin = str(body.get("coin") or "USDT").upper().strip()
        if not re.fullmatch(r"[A-Z0-9]{1,15}", coin):
            raise ApiError("укажи монету, например USDT")
        rows = await self.b.transfers.selftest(coin)
        return {"coin": coin, "ready": all(r["ready"] for r in rows),
                "rows": [{"title": r["title"], "src": r["src"], "dst": r["dst"], "ready": r["ready"],
                          "network": r.get("network"), "test_amount": r.get("test_amount"),
                          "checks": [{"status": st, "text": t} for st, t in r["checks"]]} for r in rows]}

    async def transfer_go(self, request: web.Request) -> dict:
        self._owner(request)
        body = await self._body(request)
        uid = request[USER]["id"]
        it = await self.b.transfers.execute(str(body.get("id") or ""), actor=uid)
        self._changed(f"📱 🚀 Вывод отправлен: {it['amount']:g} {it['coin']} {self._name(it['src'])} → "
                      f"{self._name(it['dst'])}, сеть {it['network']}. Сообщу, когда дойдёт")
        return {"item": {k: it.get(k) for k in ("coin", "amount", "src", "dst", "network", "status")},
                "transfers": self._transfers_dict()}

    # --- ⚖️ спред-арбитраж -----------------------------------------------------------------------------

    async def news(self, request: web.Request) -> dict:
        return {**self.b.news.status_dict(), "trade": self.b.newstrade.status_dict()}

    async def news_set(self, request: web.Request) -> dict:
        """📰 {refresh: true} — прочитать все источники сейчас; {alerts|on: bool} — только владелец."""
        body = await self._body(request)
        nw = self.b.news
        if any(k in body for k in ("trade_on", "trade_real", "trade_sell", "trade_reset")):
            from .news_ui import trade_action
            self._owner(request)
            uid = request[USER]["id"]
            action = ("on" if body.get("trade_on") else "off") if "trade_on" in body else \
                ("real2" if body.get("trade_real") and body.get("confirm") else "real" if body.get("trade_real")
                 else "demo") if "trade_real" in body else "sell" if body.get("trade_sell") else "reset"
            text, _ = await trade_action(self.b, action, uid)
            if text.startswith("Это может только"):
                raise ApiError(text, 403)
            if text.startswith("💵 Пока нельзя"):
                raise ApiError(re.sub(r"<[^>]+>", "", text)[2:300].strip(), 400)
            if action == "real":
                raise ApiError("нужно подтверждение (confirm: true)", 400)
        if "alerts" in body or "on" in body:
            self._owner(request)
            if "alerts" in body:
                nw.st["alerts"] = bool(body.get("alerts"))
            if "on" in body:
                nw.st["on"] = bool(body.get("on"))
                nw.apply()
            nw._changed()
        if body.get("refresh"):
            for text in await nw.tick(force=True):
                await self.b.notify(text)
        return {**nw.status_dict(), "trade": self.b.newstrade.status_dict()}

    async def spread(self, request: web.Request) -> dict:
        return self.b.spread.status_dict()

    async def spread_set(self, request: web.Request) -> dict:
        from . import spread as spread_mod
        from .users_ui import is_main_owner

        self._owner(request)
        uid = request[USER]["id"]
        if not is_main_owner(self.b, uid):
            raise ApiError("включает спред только главный владелец", 403)
        body = await self._body(request)
        sp = self.b.spread
        if "paper" in body:  # 🧪 тест ⇄ 💵 реальные сделки
            paper = bool(body.get("paper"))
            if not paper:
                why = spread_mod.real_problem(self.b)
                if why:
                    raise ApiError(f"пока нельзя: {why}")
                if not body.get("confirm"):
                    raise ApiError("нужно подтверждение")
            await spread_mod.set_paper(self.b, paper)
            self._changed("📱 ⚖️ Спред: " + ("тест на бумаге" if sp.st["paper"] else "💵 реальные сделки"))
        if body.get("unban"):  # 🚫 карантин проблемных монет
            coin = str(body["unban"]).upper().strip()
            if sp.unban(coin):
                self._changed(f"📱 ⚖️ Спред: {coin} вышла из карантина")
            self.b.save_trading()
        if body.get("ban"):
            coin = str(body["ban"]).upper().strip()
            if not re.fullmatch(r"[A-Z0-9]{1,15}", coin):
                raise ApiError("монета — латиницей, например LUNC")
            sp.ban(coin, 30 * 86400, "добавлено вручную из приложения", auto=False)
            self.b.save_trading()
        if "max_runs" in body:
            try:
                v = int(body["max_runs"])
            except (TypeError, ValueError):
                raise ApiError("max_runs — число") from None
            if not 1 <= v <= spread_mod.MAX_RUNS_CAP:
                raise ApiError(f"сделок одновременно: 1–{spread_mod.MAX_RUNS_CAP}")
            sp.st["max_runs"] = v
            self.b.save_trading()
        if "on" in body:
            on = bool(body.get("on"))
            text = await spread_mod.set_on(self.b, on)
            if on and not sp.st["on"]:
                raise ApiError(re.sub(r"<[^>]+>", "", text))
            self._changed("📱 ⚖️ Спред-арбитраж " + ("включён" if sp.st["on"] else "выключен")
                          + (" (реальные сделки)" if sp.live and sp.st["on"] else ""))
        return sp.status_dict()

    async def spread_check(self, request: web.Request) -> dict:
        from . import spread as spread_mod

        self._owner(request)
        body = await self._body(request)
        coin = str(body.get("coin") or "").upper().strip() or None
        if coin and not re.fullmatch(r"[A-Z0-9]{1,15}", coin):
            raise ApiError("монета — латиницей, например SOL")
        evs, empty = await spread_mod.check_evs(self.b, coin)
        return {"empty": re.sub(r"<[^>]+>", "", empty), "items": [self.b.spread.ev_dict(e) for e in evs],
                "live": self.b.spread.live}

    async def cancel_plan(self, request: web.Request) -> dict:
        body = await self._body(request)
        self.b.trader.pending.pop(str(body.get("id")), None)
        return {"ok": True}

    async def execute(self, request: web.Request) -> dict:
        self._owner(request)
        body = await self._body(request)
        t = self.b.trader
        rec = await t.execute_plan(str(body.get("id")))
        self._changed(("📱 " + t.record_text(rec)) if rec.live else None)
        return {"record": rec.__dict__, "live": rec.live}

    async def triangle(self, request: web.Request) -> dict:
        self._owner(request)
        body = await self._body(request)
        key = str(body.get("key"))
        res = self.b.scanner.last_result
        opp = next((o for o in (res.triangles if res else []) if "|".join(o.key) == key), None)
        if opp is None:
            raise ApiError("сигнал устарел, обнови сканирование")
        ex_res = await self.b.trader.execute_triangle(opp, source="manual")
        self._changed(("📱 " + ex_res.text(self._name)) if ex_res.live and ex_res.executed else None)
        return {
            "executed": ex_res.executed, "live": ex_res.live, "amount": ex_res.amount, "final": ex_res.final,
            "pnl": ex_res.pnl, "reason": ex_res.reason, "steps": ex_res.steps, "stuck": ex_res.stuck, "path": opp.path_text,
        }

    async def cancel(self, request: web.Request) -> dict:
        self._owner(request)
        body = await self._body(request)
        name = self._exchange(body.get("exchange"))
        await self.b.trader.cancel(name, str(body.get("id")), str(body.get("symbol")))
        return {"ok": True}

    async def mode(self, request: web.Request) -> dict:
        self._owner(request)
        body = await self._body(request)
        t = self.b.trader
        if body.get("live"):
            if body.get("confirm") != "LIVE":
                raise ApiError("нужно подтверждение")
            if not t.working:
                raise ApiError("сначала подключи ключ биржи")
            t.state.live = True
            t.pending.clear()  # тестовые предпросмотры не должны исполниться реально
            self._changed("🔴 <b>Реальный режим включён</b> из приложения. Остановить всё: /stop")
        else:
            t.state.live = False
            self._changed("🧪 Тестовый режим включён из приложения.")
        return {"live": t.state.live}

    async def auto(self, request: web.Request) -> dict:
        self._owner(request)
        body = await self._body(request)
        t = self.b.trader
        on = bool(body.get("on"))
        if on and not t.working and t.state.live:
            raise ApiError("для автоторговли нужен рабочий ключ биржи")
        if on and not self.b.settings.triangular_enabled:
            raise ApiError("треугольный арбитраж выключен (TRIANGULAR=0)")
        was_on = t.state.auto
        t.state.auto = on
        if on and self.b.scalper.on:
            self.b.scalper.turn_off()  # обе стратегии берут одни и те же USDT
        if on:
            t.state.paused_reason = None
            if not was_on:
                t.reset_auto_stats()
                self.b._auto_reports = 0
                self.b._auto_warned.clear()
        self._changed(f"⚙️ Автоторговля {'включена' if on else 'выключена'} из приложения "
                      f"({'реальный режим' if t.state.live else 'тест'}).")
        return {"auto": on}

    async def scalp(self, request: web.Request) -> dict:
        """Режим $5 (автопилот) из приложения: {on} — включить/выключить, {coins} — «Монеты в дело»."""
        self._owner(request)
        body = await self._body(request)
        t, sc = self.b.trader, self.b.scalper
        if "coins" in body:
            sc.st["use_coins"] = bool(body["coins"])
            self._changed("🪙 Монеты в дело: " + ("включено из приложения — лежащие монеты бот продаст в USDT и пустит "
                                                  "в торговлю (только в реальном режиме)." if sc.st["use_coins"]
                                                  else "выключено из приложения."))
            if "on" not in body:
                return {"scalp": sc.status_dict(), "auto": t.state.auto}
        on = bool(body.get("on"))
        if on and not t.working and t.state.live:
            raise ApiError("для режима $5 нужен рабочий ключ биржи")
        if on:
            note = ""
            if t.state.auto:
                t.state.auto = False
                note = " Треугольники выключены: деньги теперь нужны режиму $5."
            sc.turn_on()
            self._changed(f"🎯 Режим $5 включён из приложения ({'реальный режим' if t.state.live else 'тест'}).{note} "
                          "Состояние: /scalp")
        else:
            sc.turn_off()
            self._changed("⏸ Режим $5 выключен из приложения.")
        return {"scalp": sc.status_dict(), "auto": t.state.auto}

    async def stop(self, request: web.Request) -> dict:
        self._owner(request)
        text = await self.b.trader.panic()
        self._changed("📱 " + text)
        return {"text": html.unescape(text.replace("<b>", "").replace("</b>", ""))}

    async def demo_start(self, request: web.Request) -> dict:
        body = await self._body(request)
        try:
            amounts = sorted({float(x) for x in (body.get("amounts") or self.b.settings.demo_amounts)})
        except (TypeError, ValueError):
            raise ApiError("суммы должны быть числами") from None
        if not amounts or len(amounts) > 5 or not all(1 <= a <= 1_000_000 for a in amounts):
            raise ApiError("до 5 сумм, каждая от 1 до 1 000 000 $")
        uid = request[USER]["id"]
        self.b.demo.start(amounts, uid)
        self._changed()
        return self._demo_dict()

    async def demo_stop(self, request: web.Request) -> dict:
        self.b.demo.stop()
        self._changed()
        return self._demo_dict()

    async def ai(self, request: web.Request) -> dict:
        body = await self._body(request)
        q = str(body.get("q") or "").strip()
        if not q:
            raise ApiError("пустой вопрос")
        if not self.b.ai.configured:
            raise ApiError("ИИ не подключён: добавь в Render GEMINI_API_KEY (ключ AQ.…) или AI_API_KEY (Groq)")
        uid = request[USER]["id"]
        await self.b._refresh_balances()
        try:
            answer = await self.b.ai.ask(uid, q, self.b.ai_context())
        except AIError as e:
            raise ApiError(str(e)) from None
        proposals = [{"key": p.key, "value": p.value, "reason": p.reason, "desc": EDITABLE[p.key][1],
                      "old": float(getattr(self.b.settings, EDITABLE[p.key][0]))} for p in answer.proposals]
        plans, errors = [], []
        if answer.orders:
            if not request[OWNER]:
                errors.append("Ордера через ИИ может подтверждать только владелец бота.")
            for it in answer.orders if request[OWNER] else []:
                try:
                    name = self.b.trader.resolve_exchange(it.exchange)
                    if it.price:
                        plan = await self.b.trader.plan_limit(name, it.side, it.coin, it.amount, it.price, source="ai")
                    else:
                        plan = await self.b.trader.plan_market(name, it.side, it.coin, it.amount, source="ai")
                    d = plan_dict(plan, self.b.trader)
                    d["reason"] = it.reason
                    plans.append(d)
                except TradeError as e:
                    errors.append(f"{it.side} {it.coin}: {e}")
                except Exception as e:
                    errors.append(f"{it.side} {it.coin}: {human_error(e)}")
        return {"html": answer.html, "model": answer.model, "proposals": proposals, "plans": plans, "errors": errors}

    # --- Phantom, проверка, алерты, цена ---------------------------------------

    async def phantom(self, request: web.Request) -> dict:
        if not self.b.phantom.address:
            return {"address": ""}
        snap = await self.b.phantom_snapshot(force=request.query.get("force") == "1")
        return snap or {"address": self.b.phantom.address, "assets": [], "total_usd": 0}

    async def phantom_set(self, request: web.Request) -> dict:
        self._owner(request)
        body = await self._body(request)
        address = str(body.get("address") or "").strip()
        if len(address.split()) >= 10:
            raise ApiError("Это похоже на сид-фразу! Её нельзя давать никому. Нужен только публичный адрес")
        try:
            self.b.phantom.set_address(address)
        except WalletError as e:
            raise ApiError(str(e)) from None
        await self.b.save_extras()
        return await self.phantom(request)

    async def doctor(self, request: web.Request) -> dict:
        cached = self._doctor_cache
        if cached and time.time() - cached["at"] < 20:
            return cached
        self._doctor_cache = doctor_dict(await run_doctor(self.b))
        return self._doctor_cache

    def _alerts_list(self, chat_id: int) -> dict:
        items = self.b.alerts.for_chat(chat_id)
        return {"alerts": [{"id": a.id, "coin": a.coin, "op": a.op, "price": a.price, "exchange": a.exchange,
                            "name": self.b.scanner.display_name(a.exchange), "start_price": a.start_price,
                            "created_at": a.created_at} for a in items]}

    async def alerts(self, request: web.Request) -> dict:
        return self._alerts_list(request[USER]["id"])

    async def alert_add(self, request: web.Request) -> dict:
        body = await self._body(request)
        uid = request[USER]["id"]
        try:
            spec = parse_alert(str(body.get("text") or ""), list(self.b.scanner.exchanges))
            found = await extras_ui.first_exchange_with(self.b, spec.coin, spec.exchange)
            if not found:
                raise AlertError(f"не нашёл {spec.coin}/{self.b.settings.quote} на биржах из списка")
            self.b.alerts.add(build_alert(spec, found[1], found[0], uid))
        except AlertError as e:
            raise ApiError(str(e)) from None
        await self.b.save_extras()
        return self._alerts_list(uid)

    async def alert_delete(self, request: web.Request) -> dict:
        body = await self._body(request)
        uid = request[USER]["id"]
        self.b.alerts.remove(str(body.get("id") or ""), uid)
        await self.b.save_extras()
        return self._alerts_list(uid)

    async def price(self, request: web.Request) -> dict:
        coin = (request.query.get("coin") or "").strip().upper().split("/")[0]
        if not coin or len(coin) > 15:
            raise ApiError("укажи монету")
        rows = await extras_ui.prices_everywhere(self.b, coin)
        return {"coin": coin, "quote": self.b.settings.quote, "rows": [
            {"exchange": n, "name": self.b.scanner.display_name(n), "bid": t.get("bid"), "ask": t.get("ask"),
             "last": t.get("last"), "change": t.get("percentage")} for n, t in rows]}

    async def autostatus(self, request: web.Request) -> dict:
        self._owner(request)
        t = self.b.trader
        return {"auto": t.state.auto, "live": t.state.live, "status": t.auto_status_dict(),
                "text": html.unescape(re.sub(r"<[^>]+>", "", t.auto_status_text()))}

    async def dex_search(self, request: web.Request) -> dict:
        q = (request.query.get("q") or "").strip()
        if not q or len(q) > 64:
            raise ApiError("введи название или адрес токена")
        try:
            pairs = await self.b.dex.search(q)
        except DexError as e:
            raise ApiError(f"DexScreener: {e}") from None
        if is_address(q):
            pairs = [p for p in pairs if p.address.lower() == q.lower()] or pairs
        top = best_pairs(pairs, limit=1 if is_address(q) else 6)
        rug = await self.b.dex.rug_safe(top[0].address) if top and top[0].chain == "solana" else None
        return {"items": [p.as_dict(rug if i == 0 else None) for i, p in enumerate(top)]}

    async def dex_hot(self, request: web.Request) -> dict:
        try:
            pairs = await self.b.dex.trending("solana", limit=10)
        except DexError as e:
            raise ApiError(f"DexScreener: {e}") from None
        return {"items": [p.as_dict() for p in pairs], "radar": request[USER]["id"] in self.b.radar_chats}

    async def dex_rug(self, request: web.Request) -> dict:
        mint = (request.query.get("mint") or "").strip()
        if not SOL_ADDRESS_RE.match(mint):
            raise ApiError("нужен адрес токена Solana")
        try:
            rug = await self.b.dex.rugcheck(mint)
            pairs = best_pairs(await self.b.dex.tokens("solana", [mint]), limit=1)
        except DexError as e:
            raise ApiError(f"RugCheck: {e}") from None
        if rug is None and not pairs:
            raise ApiError("токен не найден")
        return {"rug": rug, "item": pairs[0].as_dict(rug) if pairs else None}

    async def radar(self, request: web.Request) -> dict:
        body = await self._body(request)
        uid = request[USER]["id"]
        if body.get("on"):
            self.b.radar_chats.add(uid)
        else:
            self.b.radar_chats.discard(uid)
        await self.b.save_extras()
        return {"radar": uid in self.b.radar_chats}

    async def opps(self, request: web.Request) -> dict:
        from .opps_ui import snapshot

        snap = await snapshot(self.b, force=request.query.get("force") == "1")
        return {**snap, "notify": self.b.opps_notify, "ai": self.b.ai.configured, "plan_q": PLAN_QUESTION}

    async def copy(self, request: web.Request) -> dict:
        """🐋 Копитрейдинг: кошельки, копии без денег, уроки."""
        d = self.b.copy.status_dict()
        d["searching"] = bool(self._copy_search and not self._copy_search.done())
        mt = self.b.meme
        if mt.configured:
            try:
                await asyncio.wait_for(mt.balance(max_age=30), 6)
            except asyncio.TimeoutError:
                pass
        d["real"] = mt.status_dict()
        if not request[OWNER]:  # друг видит итоги, но не адрес кошелька и не баланс
            d["real"] = {k: v for k, v in d["real"].items() if k not in ("address", "balance_sol", "balance_usd")}
        return d

    async def meme_set(self, request: web.Request) -> dict:
        """💸 Сделки: {on} / {size} / {scope} / {max_open} / {sell: mint} / {sell_all} / {buy: mint, usd};
        🧪 демо: {demo_on} / {demo_reset: usd} / {demo_sell: mint} / {demo_buy: mint, usd}."""
        self._owner(request)
        body = await self._body(request)
        mt = self.b.meme
        real_keys = ("on", "sell", "sell_all", "buy")
        if not mt.configured and any(body.get(k) for k in real_keys):
            raise ApiError(mt.key_error or "кошелёк бота не подключён: Render → Environment → SOLANA_TRADER_KEY")
        st = mt.st
        notify, events = None, []
        if "demo_on" in body:
            mt.demo["on"] = bool(body["demo_on"])
            mt.demo["started"] = True
            if mt.demo["on"] and not self.b.copy.on:
                self.b.copy.st["on"] = True
        if body.get("demo_reset"):
            try:
                usd = float(body["demo_reset"])
            except (TypeError, ValueError):
                raise ApiError("неверная сумма") from None
            mt.demo_reset(max(1.0, min(usd, 1000.0)))
        if "size" in body:
            try:
                st["size_usd"] = max(0.5, min(float(body["size"]), 50.0))
            except (TypeError, ValueError):
                raise ApiError("неверная сумма") from None
        if body.get("scope") in ("star", "good"):
            st["scope"] = body["scope"]
        if body.get("max_open") in (1, 2, 3):
            st["max_open"] = body["max_open"]
        if "on" in body and mt.configured:
            st["on"] = bool(body["on"])
            if st["on"] and not self.b.copy.on:
                self.b.copy.st["on"] = True
            notify = ("🟢 Реальное автокопирование мемкоинов включено из приложения. /meme" if st["on"]
                      else "⏸ Реальное автокопирование выключено из приложения. Позиции бот продолжает вести.")
        try:
            if body.get("sell"):
                e = await mt.sell(str(body["sell"]), "вручную из приложения")
                if e:
                    events.append(e)
            if body.get("sell_all"):
                events += await mt.sell_all("продать всё (приложение)")
            if body.get("demo_sell"):
                e = await mt.demo_sell(str(body["demo_sell"]), "вручную из приложения")
                if e:
                    events.append(e)
            if body.get("buy"):
                mint = str(body["buy"]).strip()
                if not is_address(mint):
                    raise ApiError("нужен адрес токена (mint) из DexScreener или GMGN")
                symbol = ""
                try:
                    pair = (await self.b.copy._pairs([mint])).get(mint)
                    symbol = pair.symbol if pair else ""
                except Exception:
                    pass
                events.append(await mt.buy(mint, float(body.get("usd") or st["size_usd"]), symbol=symbol))
            if body.get("demo_buy"):
                mint = str(body["demo_buy"]).strip()
                if not is_address(mint):
                    raise ApiError("нужен адрес токена (mint) из DexScreener или GMGN")
                symbol = ""
                try:
                    pair = (await self.b.copy._pairs([mint])).get(mint)
                    symbol = pair.symbol if pair else ""
                except Exception:
                    pass
                events.append(await mt.demo_buy(mint, float(body.get("usd") or st["size_usd"]), symbol=symbol))
        except (SwapError, WalletError) as e:
            raise ApiError(str(e)) from None
        self.b.save_copy()
        if events:
            from . import copy_ui
            await copy_ui.send_events(self.b, events)

        async def later():
            try:
                await self.b._backup_now()
                if notify:
                    await self.b.notify(notify)
            except Exception:
                log.exception("Фоновое сохранение после сделки")

        task = asyncio.get_running_loop().create_task(later())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        out = await self.copy(request)
        out["done"] = [html.unescape(re.sub(r"<[^>]+>", "", e["text"])) for e in events]
        return out

    async def copy_set(self, request: web.Request) -> dict:
        """{on} / {signals} / {add: адрес, name} / {remove: адрес} / {find: true} — только владелец."""
        self._owner(request)
        body = await self._body(request)
        ct = self.b.copy
        notify = None
        if "add" in body:
            try:
                await ct.add_wallet(str(body["add"]), str(body.get("name") or "")[:30])
            except WalletError as e:
                raise ApiError(str(e)) from None
            notify = f"🐋 Кошелёк добавлен из приложения: {html.escape(ct.st['wallets'][str(body['add']).strip()]['name'])}"
        if "remove" in body:
            ct.remove_wallet(str(body["remove"]))
        if "signals" in body:
            ct.st["signals"] = bool(body["signals"])
        if "on" in body:
            ct.st["on"] = bool(body["on"])
            notify = "🐋 Копитрейдинг " + ("включён" if ct.on else "выключен") + " из приложения. Подробно: /copy"
            if ct.on and not ct.st["wallets"]:
                body["find"] = True
        if body.get("find") and not (self._copy_search and not self._copy_search.done()):
            async def search():
                try:
                    report = await ct.discover(force=True)
                    self.b.save_copy()
                    if report:
                        await self.b.notify("🔎 <b>Поиск кошельков</b>\n" + "\n".join(html.escape(r) for r in report))
                except Exception as e:
                    log.info("Поиск кошельков из приложения: %s", e)
                    ct.last_error = f"поиск кошельков: {e}"
            self._copy_search = asyncio.get_running_loop().create_task(search())
        self.b.save_copy()

        async def later():
            try:
                await self.b._backup_now()
                if notify:
                    await self.b.notify(notify)
            except Exception:
                log.exception("Фоновое сохранение копитрейдинга")

        task = asyncio.get_running_loop().create_task(later())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return await self.copy(request)

    async def mentors(self, request: web.Request) -> dict:
        """🎓 Трейдеры YouTube/Twitch: счёт каждого, разобранные ролики, прогнозы на проверке, советы."""
        mt = self.b.mentors
        if mt.seed():
            self.b.save_copy()
        d = mt.status_dict()
        d["owner"] = bool(request[OWNER])
        d["videos_per_day"] = VIDEOS_PER_DAY
        d["train"] = mt.train.status_dict()
        d["live"] = mt.live.status_dict()
        pulse = getattr(self.b, "pulse", None)
        d["pulse"] = pulse.status_dict() if pulse is not None else None
        return d

    async def mentors_set(self, request: web.Request) -> dict:
        """{on} / {notify} / {add: ссылка} / {remove: id} / {run: true} / {scout} / {train} / {live} — только владелец."""
        self._owner(request)
        body = await self._body(request)
        mt = self.b.mentors
        done = []
        if "on" in body:
            mt.st["on"] = bool(body["on"])
        if "notify" in body:
            mt.st["notify"] = bool(body["notify"])
        sc = body.get("scout")
        if isinstance(sc, dict):  # 🔭 разведчик: {on} / {find: true}
            if "on" in sc:
                mt.scout.st["on"] = bool(sc["on"])
                mt._changed()
            if sc.get("find") and not mt.scout.busy:
                from . import mentors_ui
                task = asyncio.get_running_loop().create_task(
                    mentors_ui.scout_find(self.b, request[USER]["id"]))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
                done.append("Ищу трейдеров — итог придёт в чат через 1–2 минуты")
            if sc.get("history") and not mt.scout.busy:
                from . import mentors_ui
                task = asyncio.get_running_loop().create_task(mentors_ui.scout_history(self.b, request[USER]["id"]))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
                done.append("Считаю историю прогнозов — рейтинг придёт в чат")
        pl = body.get("pulse")
        pulse = getattr(self.b, "pulse", None)
        if isinstance(pl, dict) and pulse is not None:  # ⚡ пульс рынка: {on} / {notify}
            for k in ("on", "notify"):
                if k in pl:
                    pulse.st[k] = bool(pl[k])
            pulse._changed()
        lv = body.get("live")
        if isinstance(lv, dict):  # 🎥 стримы вживую: {on} / {every_min} / {notify} / {now: ник}
            from .livewatch import INTERVALS, NOTIFY_MODES
            lst = mt.live.st
            if "on" in lv:
                lst["on"] = bool(lv["on"])
            if lv.get("every_min") is not None:
                try:
                    m = int(lv["every_min"])
                except (TypeError, ValueError):
                    raise ApiError("интервал — число минут") from None
                if m not in INTERVALS:
                    raise ApiError(f"интервал: {', '.join(map(str, INTERVALS))} мин")
                lst["every_min"] = m
            if "notify" in lv:
                if lv["notify"] not in NOTIFY_MODES:
                    raise ApiError("неизвестный режим сообщений")
                lst["notify"] = lv["notify"]
            if "mirror" in lv:  # 🪞 повтор стримеров на демо
                mt.live.mirror.st["on"] = bool(lv["mirror"])
            login = str(lv.get("now") or "").lower()[:25]
            if login and login in lst["sessions"] and not mt.live.lock.locked():
                from . import mentors_ui
                lst["focus"] = login
                task = asyncio.get_running_loop().create_task(mentors_ui.live_now(self.b, request[USER]["id"], login))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
                done.append("Смотрю эфир — разбор придёт в чат через минуту")
            mt._changed()
        tr = body.get("train")
        if isinstance(tr, dict):  # 🏋️ тренировка: {on} / {signals} / {notify} / {reset: $}
            for k in ("on", "signals", "notify"):
                if k in tr:
                    mt.train.st[k] = bool(tr[k])
            if tr.get("reset"):
                try:
                    usd = float(tr["reset"])
                except (TypeError, ValueError):
                    raise ApiError("сумма — число") from None
                mt.train.reset(max(1.0, min(usd, 1000.0)))
                done.append(f"Тренировка заново: по ${usd:g} у каждой стратегии")
            mt._changed()
        if "remove" in body:
            src = mt.st["sources"].get(str(body["remove"]))
            if src:
                mt.remove(src)
        if body.get("add"):
            link = str(body["add"]).strip()[:200]
            try:
                src, text = await mt.add_link(link)
            except Exception as e:
                raise ApiError(str(e)[:200]) from None
            if text.startswith("video:"):  # ролик разбирается 30–90 с — в фоне, итог придёт в чат
                from . import mentors_ui
                task = asyncio.get_running_loop().create_task(
                    mentors_ui.analyze_link(self.b, request[USER]["id"], text[6:]))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
                done.append("Смотрю ролик — разбор придёт в чат через 1–2 минуты")
            elif src is None:
                raise ApiError(html.unescape(re.sub(r"<[^>]+>", "", text)))
            else:
                done.append(html.unescape(re.sub(r"<[^>]+>", "", text)))
        if body.get("run") and not mt.busy:
            from . import mentors_ui
            for s in mt.active("youtube"):
                s["checked_at"] = 0.0
            task = asyncio.get_running_loop().create_task(mentors_ui.mentors_tick(self.b))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            done.append("Проверяю каналы — новые разборы придут в чат")
        self.b.save_copy()
        out = await self.mentors(request)
        out["done"] = done
        return out

    async def profit(self, request: web.Request) -> dict:
        try:
            amount = float(request.query.get("amount") or 0) or None
        except ValueError:
            amount = None
        if amount is not None:
            amount = max(1.0, min(amount, 1_000_000.0))
        d = self.b.profit.status_dict(amount)
        d["owner"] = bool(request[OWNER])
        try:
            d["autonomy"] = self.b.autonomy.status_dict()
        except Exception as e:
            log.warning("Автомат: %s", e)
        from .demo_report import rows as demo_rows
        d["demos"] = demo_rows(self.b)  # 🧪 вся демо-торговля: что работает и почему нет сделок
        return d

    async def profit_set(self, request: web.Request) -> dict:
        """{guard} / {amount} / {resume: pilot|meme} / {unmute: copy} / {demos_on} — только владелец."""
        self._owner(request)
        body = await self._body(request)
        p = self.b.profit
        done = []
        if "guard" in body:
            p.st["guard"] = bool(body["guard"])
            done.append("Страж прибыли " + ("включён" if p.st["guard"] else "выключен"))
        if body.get("amount"):
            try:
                p.st["amount"] = max(1.0, min(float(body["amount"]), 1_000_000.0))
            except (TypeError, ValueError):
                raise ApiError("сумма — число") from None
        from .profit import ROUTES
        if body.get("resume") in ROUTES:
            done.append(p.resume(body["resume"]))
            self.b.save_trading()
        if body.get("unmute"):
            done.append(p.unmute(str(body["unmute"])))
        a = self.b.autonomy
        if "auto" in body:  # ♾ полный автомат; настоящие деньги разрешаются только в Telegram (двойное подтверждение)
            a.set_on(bool(body["auto"]))
            done.append("♾ Автомат " + ("включён" if a.on else "выключен"))
        if "auto_every" in body:
            from .autonomy import EVERY_CHOICES
            try:
                h = int(body["auto_every"])
            except (TypeError, ValueError):
                raise ApiError("auto_every — число часов") from None
            if h not in EVERY_CHOICES:
                raise ApiError("отчёт: раз в 3, 6, 12, 24 ч или 0 — выключить")
            a.st["every_h"] = h
            done.append(f"«Результат» раз в {h} ч" if h else "«Результат» выключен")
        if body.get("auto_real") is False:
            done.append(a.allow_real(False))
            self.b.save_trading()
        if body.get("demos_on"):  # ▶️ включить всё демо (только виртуальные деньги)
            from .demo_report import enable_all
            on = enable_all(self.b)
            done.append("▶️ Включил: " + ", ".join(on) if on else "✅ Всё демо уже включено")
            self.b.save_trading()
        p._changed()
        self.b.save_copy()
        out = await self.profit(request)
        out["done"] = done
        return out

    async def opps_notify(self, request: web.Request) -> dict:
        self._owner(request)
        body = await self._body(request)
        self.b.opps_notify = bool(body.get("on"))
        await self.b.save_extras()
        return {"notify": self.b.opps_notify}

    async def set_setting(self, request: web.Request) -> dict:
        body = await self._body(request)
        key = str(body.get("key"))
        if key not in EDITABLE:
            raise ApiError("неизвестная настройка")
        if key in RISK_KEYS:
            self._owner(request)
        try:
            value = float(body.get("value"))
        except (TypeError, ValueError):
            raise ApiError("значение должно быть числом") from None
        err = self.b.apply_setting(key, value)
        if err:
            raise ApiError(f"{EDITABLE[key][1]}: {err}")
        self._changed()
        return {"settings": self._settings_dict()}
