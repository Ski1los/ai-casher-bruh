"""v59: 🧭 экономия трафика по темпу «сейчас» (МБ в час), а не по среднему за месяц.

Случай со скриншота Render: 8 декабря, бот проработал на Render 12 часов и потратил 124 МБ (≈10 МБ/ч). Среднее за
месяц выглядит безобидно (~0.5 ГБ), но если так работать круглые сутки до конца месяца — выйдет ~5.8 ГБ > 5 ГБ."""

from __future__ import annotations

import calendar

import pytest

from bot import traffic as tm

MB = tm.MB
DEC8 = calendar.timegm((2026, 12, 8, 15, 0, 0))


@pytest.fixture(autouse=True)
def _restore_meter(monkeypatch):
    monkeypatch.setattr(tm, "_meter", tm._meter)


def netdev(path, total):
    path.write_text("Inter-|   Receive |  Transmit\n face |bytes packets|bytes packets\n"
                    f"  eth0: {total} 1 0 0 0 0 0 0 0 1 0 0 0 0 0 0\n")


def meter(tmp_path, monkeypatch, used=124 * MB):
    monkeypatch.setenv("TRAFFIC_BUDGET_GB", "4")
    p = tmp_path / "dev"
    netdev(p, 0)
    m = tm.Traffic(netdev=str(p), host="render")
    m.st.update(month="2026-12", used=used)
    return m, p


def drive(m, p, start, minutes, mb_per_h, total=0):
    """Каждые 2 минуты бот учитывает трафик; темп mb_per_h делится на нынешний множитель экономии."""
    t = start
    for _ in range(minutes // 2):
        t += 120
        total += int(mb_per_h * MB / 30 / m.factor(t))
        netdev(p, total)
        m.update(t)
    return t, total


def test_month_end():
    assert tm.month_end(DEC8) == calendar.timegm((2027, 1, 1, 0, 0, 0))
    assert tm.month_end(calendar.timegm((2026, 11, 30, 23, 0, 0))) == calendar.timegm((2026, 12, 1, 0, 0, 0))


def test_screenshot_case_old_average_looks_fine_but_pace_does_not(tmp_path, monkeypatch):
    m, p = meter(tmp_path, monkeypatch)
    assert m.projected(DEC8) < 0.6 * tm.GB and m.level(DEC8) == 0  # по среднему за месяц — «всё отлично»
    assert m.rate(DEC8) is None
    t, _ = drive(m, p, DEC8, 30, 10)  # полчаса по 10 МБ/ч
    r = m.pace(t)
    assert r is not None and abs(r * 3600 / MB - 10) < 1
    assert m.pace_projected(t) > 5 * tm.GB
    assert m.level(t) >= 1 and m.st["pace"] >= 1  # экономия включилась сама
    text = m.text(t)
    assert "Темп сейчас" in text and "МБ/ч" in text and "чтобы уложиться" in text
    assert m.runs_out(t) is not None  # и честно пишет, когда кончится при таком темпе


def test_controller_settles_without_flapping(tmp_path, monkeypatch):
    m, p = meter(tmp_path, monkeypatch)
    t, total = drive(m, p, DEC8, 6 * 60, 10)
    levels = []
    for _ in range(12):
        t, total = drive(m, p, t, 60, 10, total)
        levels.append(m.st["pace"])
    assert levels[-1] in (1, 2) and len(set(levels[-6:])) == 1  # нашёл режим и держит его
    assert m.rate(t) * 3600 <= m.allowed_rate(t) * 3600 * 1.05  # в бюджет укладывается


def test_eases_back_when_traffic_drops(tmp_path, monkeypatch):
    m, p = meter(tmp_path, monkeypatch)
    m.st.update(pace=2, pace_at=DEC8)
    t, _ = drive(m, p, DEC8, 3 * 60, 1)  # бот почти ничего не качает — экономия не нужна
    assert m.st["pace"] < 2


def test_pace_resets_with_month_and_counts_hours(tmp_path, monkeypatch):
    m, p = meter(tmp_path, monkeypatch)
    m.st.update(pace=2, pace_at=DEC8)
    t, _ = drive(m, p, DEC8, 120, 1)
    assert m.st["up"] >= 3600
    assert "Работал на Render" in m.text(t) and "750" in m.text(t)
    netdev(p, 0)
    m.update(calendar.timegm((2027, 1, 1, 0, 5, 0)))
    assert m.st["pace"] == 0 and m.st["used"] == 0 and m.st["up"] == 0
