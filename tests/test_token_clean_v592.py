"""Токен, скопированный с телефона: чистим невидимый мусор, подсказка не раскрывает секрет."""
import pytest

from bot.config import telegram_token, token_hint

GOOD = "123456789:" + "A" * 17 + "b_-" + "c" * 15  # 35 символов секретной части


@pytest.mark.parametrize("raw", [
    GOOD,
    f"  {GOOD}  ",
    f"\u200b{GOOD}\ufeff",
    f'"{GOOD}"',
    f"<{GOOD}>",
    f"«{GOOD}»",
    f"bot{GOOD}",
    f"{GOOD}\u00a0",
])
def test_token_cleaned(monkeypatch, raw):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", raw)
    assert telegram_token() == GOOD


def test_empty_token(monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    assert telegram_token() == ""


def test_hint_never_shows_secret():
    h = token_hint(GOOD)
    assert "123456789" in h and "35" in h
    assert GOOD.split(":")[1] not in h and "AAAA" not in h and "посторонних" not in h


def test_hint_flags_cyrillic_lookalikes():
    bad = GOOD.replace("A", "А", 2)  # русская «А»
    h = token_hint(bad)
    assert "посторонних символов: 2" in h


def test_hint_bad_shape():
    assert "номер бота ?" in token_hint("abc")


def test_bad_token_text_mentions_env_and_no_revoke():
    import main
    t = main.bad_token_text(GOOD)
    assert ".env" in t and "Revoke" in t and GOOD.split(":")[1] not in t
