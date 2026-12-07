"""🎯 Правила выхода снайпера и их самонастройка по фактам (v54).

Одно правило выхода (exit_rule) работает и в живом ведении позиции, и в проверке «а что было бы, если…».
Как бот подбирает лучшие правила:
  • за каждой сделкой бот следит 6 часов от покупки, даже если уже продал: каждые 5 минут записывает максимум,
    минимум и последнюю цену (путь цены, ≤ 72 точек);
  • набрав 15+ путей, он прогоняет их через ~200 вариантов правил (стоп 15–30%, безубыток, половина на +50…+200%,
    трейлинг) с осторожными допущениями: внутри 5 минут сначала срабатывает стоп, продажа по стопу — с проскальзыванием;
  • новые правила берутся, только если они лучше текущих и в целом (минимум на 2 п.п. за сделку), и на каждой
    половине сделок отдельно (защита от подгонки под случайность). Стоп шире 30% бот не поставит никогда.
"""

from __future__ import annotations

import itertools

BUCKET_SEC = 300
PATH_MAX = 72                 # 6 часов по 5 минут
BE_LOCK = 0.03                # безубыток: после +be_at стоп переезжает на +3% (покрыть комиссии)
FLAT_BUCKETS = 12             # час
FLAT_MAX = 0.10
STOP_SLIP = 0.03              # продажа по стопу в обвале — хуже на 3 п.п.
TUNE_MIN = 15
TUNE_GAIN = 2.0               # п.п. за сделку
DEFAULT_EXIT = {"stop": 0.25, "be_at": 0.25, "half_at": 1.0, "trail_at": 0.4, "trail_gap": 0.2}
GRID = {"stop": (0.15, 0.2, 0.25, 0.3), "be_at": (0.0, 0.2, 0.35), "half_at": (0.5, 1.0, 2.0),
        "trail_at": (0.25, 0.4, 0.7), "trail_gap": (0.15, 0.25, 0.35)}
WHY = {"stop": "стоп −{stop:.0%}", "be": "был +{be_at:.0%}, вернулся к цене входа — безубыток",
       "half": "+{half_at:.0%}: забираю половину (вложенное вернул)",
       "trail": "откат {trail_gap:.0%} от максимума — фиксирую", "flat": "за час не пошёл"}


def exit_rule(r: float, mx: float, half: bool, age_sec: float, x: dict) -> tuple[str | None, bool]:
    """r — текущий результат (доля), mx — максимум с покупки. → (ключ причины, продать только половину?)"""
    if r <= -x["stop"]:
        return "stop", False
    if x.get("be_at") and mx >= x["be_at"] and r <= BE_LOCK:
        return "be", False
    if not half and r >= x["half_at"]:
        return "half", True
    if mx >= x["trail_at"] and 1 + r <= (1 + mx) * (1 - x["trail_gap"]):
        return "trail", False
    if age_sec >= FLAT_BUCKETS * BUCKET_SEC and mx < FLAT_MAX and r < 0:
        return "flat", False
    return None, False


def why_text(key: str, x: dict) -> str:
    return WHY.get(key, key).format(**x)


def rules_text(x: dict) -> str:
    be = f", с +{x['be_at']:.0%} — безубыток" if x.get("be_at") else ""
    return (f"стоп −{x['stop']:.0%}{be}, +{x['half_at']:.0%} — продам половину, после +{x['trail_at']:.0%} стоп "
            f"тянется за ценой (откат {x['trail_gap']:.0%})")


def add_point(path: list, age_sec: float, pct: float) -> None:
    """Путь цены: [[макс, мин, последняя] в % от входа] по 5 минут."""
    i = int(age_sec // BUCKET_SEC)
    if i >= PATH_MAX:
        return
    v = round(pct, 1)
    while len(path) < i:  # пропуски (не было цены) — повторяем последнюю
        last = path[-1][2] if path else 0.0
        path.append([last, last, last])
    if len(path) == i:
        path.append([v, v, v])
    else:
        b = path[i]
        b[0], b[1], b[2] = max(b[0], v), min(b[1], v), v


def simulate(path: list, rt: float, x: dict) -> float:
    """Итог сделки в % при правилах x на записанном пути (осторожно: внутри 5 минут сначала минимум)."""
    mx = 0.0
    half = False
    got = 0.0       # % от всей позиции, уже зафиксированный
    left = 1.0
    cost = min(0.0, rt) * 100
    for i, (hi, lo, close) in enumerate(path):
        # внутри 5 минут порядок неизвестен: защитные выходы — по максимуму прошлых отрезков (осторожно),
        # новый максимум отрезка учитывается со следующего
        if lo / 100 <= -x["stop"]:
            return got + left * (-x["stop"] * 100 - STOP_SLIP * 100) + cost
        if x.get("be_at") and mx >= x["be_at"] and lo / 100 <= BE_LOCK:
            return got + left * BE_LOCK * 100 + cost
        if mx >= x["trail_at"]:
            level = (1 + mx) * (1 - x["trail_gap"]) - 1
            if lo / 100 <= level:
                return got + left * level * 100 + cost
        mx = max(mx, hi / 100)
        if not half and hi / 100 >= x["half_at"]:
            got += 0.5 * x["half_at"] * 100
            left, half = 0.5, True
        if i + 1 >= FLAT_BUCKETS and mx < FLAT_MAX and close < 0:
            return got + left * close + cost
    last = path[-1][2] if path else 0.0
    return got + left * last + cost


def avg(paths: list[dict], x: dict) -> float:
    return sum(simulate(p["p"], p.get("rt", 0.0), x) for p in paths) / len(paths) if paths else 0.0


def tune(paths: list[dict], cur: dict) -> tuple[dict, float, float] | None:
    """Лучшие правила по записанным путям. None — данных мало или текущие не хуже.
    → (правила, средний итог текущих, средний итог новых)."""
    paths = [p for p in paths if p.get("p")]
    if len(paths) < TUNE_MIN:
        return None
    even, odd = paths[::2], paths[1::2]
    base_all, base_e, base_o = avg(paths, cur), avg(even, cur), avg(odd, cur)
    best, best_all = None, base_all + TUNE_GAIN
    keys = list(GRID)
    for combo in itertools.product(*(GRID[k] for k in keys)):
        x = dict(zip(keys, combo, strict=True))
        if x["trail_at"] >= x["half_at"] * 1.5 or (x["be_at"] and x["be_at"] >= x["trail_at"] * 1.5):
            continue  # бессмысленные сочетания
        a = avg(paths, x)
        if a <= best_all:
            continue
        if avg(even, x) <= base_e or avg(odd, x) <= base_o:
            continue  # лучше только на части сделок — похоже на случайность
        best, best_all = x, a
    if best is None:
        return None
    return best, round(base_all, 2), round(best_all, 2)
