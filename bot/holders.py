"""🕵️ Разбор холдеров мемкоина (v64): кто на самом деле держит токен.

Берём полный бесплатный отчёт RugCheck (без ключа) и смотрим на то, что не видно по графику:
- связанные кошельки (insiderNetworks): RugCheck прослеживает, кто кого пополнял и кто кому переводил токены.
  Если одна «семья» кошельков держит большую долю — это один человек под масками, и продаст он разом;
- кошелёк создателя (creator/creatorBalance): сколько токенов всё ещё у разработчика;
- инсайдеры в топ-20 (флаг insider у холдера): кошельки, связанные с разработчиком/командой — дев «сам закупается»;
- «близнецы»: несколько крупных кошельков с почти одинаковым количеством токенов — так выглядит бандл, когда дев
  покупает с пачки кошельков одинаковыми суммами в один момент;
- серийный дев (creatorTokens): создатель уже запускал много токенов — типичный конвейер рагпуллов;
- топ-10 без пулов: пул ликвидности и локеры в списке холдеров — не киты, их вычитаем, иначе всё выглядит опасно.

Честно: это фильтр, а не гарантия. Отчёт RugCheck может отставать от блокчейна на минуты, а хитрый дев может
пополнить кошельки через биржу — тогда связь не видна никому. Поэтому разбор только ЗАПРЕЩАЕТ сделки
(жёсткие признаки) или снижает оценку, но никогда не добавляет баллов.
"""

from __future__ import annotations

# пороги: выше — сделки нет совсем; между «мягким» и «жёстким» — минус к оценке снайпера
CLUSTER_BLOCK = 0.20      # одна группа связанных кошельков держит ≥ 20% — продадут разом
CLUSTER_SOFT = 0.05
INSIDER_BLOCK = 0.20      # кошельки-инсайдеры в топ-20 вместе держат ≥ 20%
INSIDER_SOFT = 0.05
DEV_BLOCK = 0.10          # у кошелька создателя ≥ 10% (GMGN-порог 15% остаётся для его цифр)
DEV_SOFT = 0.05
TWINS_BLOCK = 4           # ≥ 4 крупных кошелька с одинаковым количеством токенов…
TWINS_BLOCK_PCT = 0.08    # …и вместе ≥ 8% — бандл
TWINS_SOFT = 3
TWINS_TOL = 0.015         # «одинаково» — разница ≤ 1,5%
TWINS_MIN_PCT = 0.005     # мелочь (< 0,5% у кошелька) не считаем
SERIAL_BLOCK = 10         # дев уже запустил ≥ 10 других токенов
SERIAL_SOFT = 3
TOP10_BLOCK = 0.50
CLUSTER_WATCH = 0.05      # после покупки следим за группой, если она держала ≥ 5%

POOL_TYPES = {"AMM", "LOCKER"}
BURN_OWNERS = {"1nc1nerator11111111111111111111111111111111", "11111111111111111111111111111111"}


def _num(v) -> float | None:
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _twins(rows: list[tuple[float, float]]) -> tuple[int, float]:
    """rows — (количество токенов, доля). Самая большая группа почти одинаковых: (сколько кошельков, их доля)."""
    rows = sorted((r for r in rows if r[0] > 0 and r[1] >= TWINS_MIN_PCT), key=lambda r: r[0])
    best = (0, 0.0)
    i = 0
    while i < len(rows):
        j = i
        while j + 1 < len(rows) and rows[j + 1][0] <= rows[i][0] * (1 + TWINS_TOL):
            j += 1
        n, pct = j - i + 1, sum(r[1] for r in rows[i:j + 1])
        if n > best[0] or (n == best[0] and pct > best[1]):
            best = (n, pct)
        i = j + 1
    return best if best[0] >= 2 else (0, 0.0)


def analyze(data: dict | None) -> dict | None:
    """Полный отчёт RugCheck → короткая выжимка (доли 0..1). None — данных о холдерах нет."""
    if not isinstance(data, dict):
        return None
    token = data.get("token") if isinstance(data.get("token"), dict) else {}
    supply = _num(token.get("supply")) or 0.0
    holders = [h for h in (data.get("topHolders") or []) if isinstance(h, dict)]
    if not holders and supply <= 0:
        return None
    known = data.get("knownAccounts") if isinstance(data.get("knownAccounts"), dict) else {}
    vaults = set()
    for m in data.get("markets") or []:
        if isinstance(m, dict):
            vaults.update(str(m.get(k)) for k in ("liquidityA", "liquidityB", "liquidityAAccount", "liquidityBAccount")
                          if m.get(k))

    def is_pool(h: dict) -> bool:
        for a in (h.get("owner"), h.get("address")):
            tag = known.get(a) if a else None
            if isinstance(tag, dict) and str(tag.get("type") or "").upper() in POOL_TYPES:
                return True
        return h.get("address") in vaults or h.get("owner") in vaults or h.get("owner") in BURN_OWNERS

    real = [h for h in holders if not is_pool(h)]
    pct = [(_num(h.get("pct")) or 0.0) / 100 for h in real]
    out: dict = {"top10x": round(min(1.0, sum(pct[:10])), 4) if real else None}

    creator = data.get("creator")
    dev = None
    if supply > 0 and data.get("creatorBalance") is not None:
        dev = min(1.0, (_num(data.get("creatorBalance")) or 0.0) / supply)
    if creator:  # дев держит через свой кошелёк в топе (creatorBalance бывает пустым)
        in_top = sum(p for h, p in zip(real, pct) if h.get("owner") == creator)
        dev = max(dev or 0.0, in_top) if (dev is not None or in_top) else dev
    out["dev"] = round(dev, 4) if dev is not None else None

    out["insider_top"] = round(min(1.0, sum(p for h, p in zip(real, pct) if h.get("insider"))), 4) if real else None

    nets = [n for n in (data.get("insiderNetworks") or []) if isinstance(n, dict)]
    best, best_n = 0.0, 0
    if supply > 0:
        for n in nets:
            amt = _num(n.get("currentHolding"))
            if amt is None:
                amt = _num(n.get("tokenAmount"))
            share = min(1.0, (amt or 0.0) / supply)
            if share > best:
                best, best_n = share, int(_num(n.get("activeAccounts")) or _num(n.get("size")) or 0)
    out["cluster"] = round(best, 4) if (nets or data.get("graphInsidersDetected") is not None) and supply > 0 else None
    out["cluster_n"] = best_n
    out["clusters"] = len(nets)

    rows = [(_num(h.get("uiAmount")) or _num(h.get("amount")) or 0.0, p) for h, p in zip(real, pct)
            if h.get("owner") != creator]
    out["twins"], tw_pct = _twins(rows)
    out["twins_pct"] = round(tw_pct, 4)

    mint = data.get("mint")
    others = {t.get("mint") for t in (data.get("creatorTokens") or []) if isinstance(t, dict) and t.get("mint")}
    others.discard(mint)
    out["serial"] = len(others)
    out["total"] = int(_num(data.get("totalHolders")) or 0) or None
    # «чистые» крупные холдеры (не пул, не дев, не инсайдер) — кандидаты в слежку: бот прочитает
    # их историю и возьмёт тех, кто в плюсе (bot/copytrade.py: note_holders)
    out["owners"] = [h["owner"] for h in real if h.get("owner") and h.get("owner") != creator
                     and not h.get("insider")][:8]
    return out


def blocks(h: dict | None) -> list[tuple[str, str]]:
    """Жёсткие признаки: [(ключ, текст)] — с ними мемкоин не покупаем."""
    if not h:
        return []
    out = []
    if (h.get("cluster") or 0) >= CLUSTER_BLOCK:
        n = h.get("cluster_n") or 0
        out.append(("cluster", f"связанные кошельки{f' ({n} шт.)' if n else ''} держат {h['cluster']:.0%}"))
    if (h.get("insider_top") or 0) >= INSIDER_BLOCK:
        out.append(("insider_top", f"инсайдеры дева в топ-20 держат {h['insider_top']:.0%}"))
    if (h.get("dev") or 0) >= DEV_BLOCK:
        out.append(("dev_hold", f"у кошелька создателя {h['dev']:.0%}"))
    if (h.get("twins") or 0) >= TWINS_BLOCK and (h.get("twins_pct") or 0) >= TWINS_BLOCK_PCT:
        out.append(("twins", f"бандл: {h['twins']} кошелька с одинаковым числом токенов держат {h['twins_pct']:.0%}"))
    if (h.get("serial") or 0) >= SERIAL_BLOCK:
        out.append(("serial", f"серийный дев: уже запустил {h['serial']} токенов"))
    if (h.get("top10x") or 0) > TOP10_BLOCK:
        out.append(("top10x", f"топ-10 (без пула) держат {h['top10x']:.0%}"))
    return out


def minus(h: dict | None) -> list[tuple[float, str]]:
    """Мягкие признаки: [(минус баллов, текст)] — снижают оценку, но не запрещают."""
    if not h:
        return []
    out = []
    c = h.get("cluster") or 0
    if CLUSTER_SOFT <= c < CLUSTER_BLOCK:
        out.append((-8, f"связанные кошельки {c:.0%}"))
    i = h.get("insider_top") or 0
    if INSIDER_SOFT <= i < INSIDER_BLOCK:
        out.append((-6, f"инсайдеры {i:.0%}"))
    d = h.get("dev") or 0
    if DEV_SOFT <= d < DEV_BLOCK:
        out.append((-4, f"у дева {d:.0%}"))
    tw = h.get("twins") or 0
    if tw >= TWINS_SOFT and not (tw >= TWINS_BLOCK and (h.get("twins_pct") or 0) >= TWINS_BLOCK_PCT):
        out.append((-6, f"{tw} кошелька-близнеца"))
    s = h.get("serial") or 0
    if SERIAL_SOFT <= s < SERIAL_BLOCK:
        out.append((-6, f"дев запускал {s} токенов"))
    return out


def lines(h: dict | None) -> list[str]:
    """Строки для /rug и карточек: что видно о холдерах."""
    if not h:
        return []
    bad = {k for k, _ in blocks(h)}
    out = ["🕵️ <b>Кто держит токен</b>"]

    def row(key: str, ok: bool, text: str) -> None:
        out.append(("🔴 " if key in bad else "🟢 " if ok else "🟡 ") + text)

    if h.get("cluster") is not None:
        c = h["cluster"]
        row("cluster", c < CLUSTER_SOFT, "связанных кошельков нет" if not h.get("clusters") else
            f"связанные кошельки: групп {h['clusters']}, крупнейшая держит {c:.0%}")
    if h.get("dev") is not None:
        row("dev_hold", h["dev"] < DEV_SOFT, f"у создателя {h['dev']:.1%}")
    if h.get("insider_top") is not None:
        row("insider_top", h["insider_top"] < INSIDER_SOFT, f"инсайдеры в топ-20: {h['insider_top']:.0%}")
    if h.get("twins"):
        row("twins", h["twins"] < TWINS_SOFT, f"кошельков-близнецов (одинаковые суммы): {h['twins']}, "
            f"вместе {h['twins_pct']:.0%}")
    if h.get("serial"):
        row("serial", h["serial"] < SERIAL_SOFT, f"другие токены этого дева: {h['serial']}")
    if h.get("top10x") is not None:
        row("top10x", h["top10x"] < 0.3, f"топ-10 без пула: {h['top10x']:.0%}")
    return out if len(out) > 1 else []
