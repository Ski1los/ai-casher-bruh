"""🔁 Запасной хостинг обновляется сам с GitHub: git fetch → merge → (pip) → перезапуск; откат, если библиотеки не встали."""
import asyncio
import subprocess

import pytest

from bot import gitupdate

GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}


def git(cwd, *args):
    import os
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
                          env={**os.environ, **GIT_ENV}).stdout.strip()


@pytest.fixture
def repos(tmp_path):
    """origin (как GitHub), upstream (куда «я» пушу) и host (клон на Wispbyte)."""
    origin, up, host = tmp_path / "origin.git", tmp_path / "up", tmp_path / "host"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    git(tmp_path, "clone", "-q", str(origin), str(up))
    git(up, "checkout", "-q", "-b", "main")
    (up / "requirements.txt").write_text("aiohttp\n")
    (up / "main.py").write_text("v = 1\n")
    git(up, "add", ".")
    git(up, "commit", "-qm", "v1")
    git(up, "push", "-q", "origin", "main")
    git(tmp_path, "clone", "-q", str(origin), str(host))
    (host / ".env").write_text("TELEGRAM_BOT_TOKEN=x\n")  # секреты хостинга не трогаем
    return up, host


def push(up, name, text, msg):
    (up / name).write_text(text)
    git(up, "add", ".")
    git(up, "commit", "-qm", msg)
    git(up, "push", "-q", "origin", "main")


def test_enabled_only_on_backup_host(tmp_path):
    (tmp_path / ".git").mkdir()
    assert gitupdate.enabled({"HOST_NAME": "wispbyte"}, tmp_path)
    assert not gitupdate.enabled({"HOST_NAME": "wispbyte", "RENDER": "true"}, tmp_path)  # Render — Deploy Hook
    assert not gitupdate.enabled({"HOST_NAME": "wispbyte", "GIT_UPDATE": "0"}, tmp_path)
    assert not gitupdate.enabled({"HOST_NAME": "Render"}, tmp_path)
    assert not gitupdate.enabled({}, tmp_path)  # свой компьютер — сами не качаем
    assert gitupdate.enabled({"GIT_UPDATE": "1"}, tmp_path)
    assert not gitupdate.enabled({"HOST_NAME": "wispbyte"}, tmp_path / "nope")  # не клон git


def test_no_news_then_update(repos, monkeypatch):
    up, host = repos
    pips = []

    async def fake_pip(req, root):
        pips.append(req)
        return 0, ""

    monkeypatch.setattr(gitupdate, "pip_install", fake_pip)

    async def flow():
        assert await gitupdate.check(host) is None
        push(up, "main.py", "v = 2\n", "v2")
        sha = await gitupdate.check(host)
        assert sha and len(sha) == 7
        ok, msg = await gitupdate.apply(host)
        assert ok and "→" in msg
        assert (host / "main.py").read_text() == "v = 2\n" and (host / ".env").exists()
        assert pips == []  # requirements.txt не менялся — pip не запускаем (экономим диск и время)
        assert await gitupdate.check(host) is None

    asyncio.run(flow())


def test_requirements_change_runs_pip(repos, monkeypatch):
    up, host = repos
    pips = []

    async def fake_pip(req, root):
        pips.append(req.read_text())
        return 0, ""

    monkeypatch.setattr(gitupdate, "pip_install", fake_pip)
    push(up, "requirements.txt", "aiohttp\nccxt\n", "deps")

    async def flow():
        assert await gitupdate.check(host)
        assert (await gitupdate.apply(host))[0]

    asyncio.run(flow())
    assert pips == ["aiohttp\nccxt\n"]


def test_failed_pip_rolls_back(repos, monkeypatch):
    up, host = repos
    old = git(host, "rev-parse", "HEAD")

    async def bad_pip(req, root):
        return 1, "No space left on device"

    monkeypatch.setattr(gitupdate, "pip_install", bad_pip)
    push(up, "requirements.txt", "huge-package\n", "deps")
    push(up, "main.py", "v = 3\n", "v3")

    async def flow():
        assert await gitupdate.check(host)
        ok, msg = await gitupdate.apply(host)
        assert not ok and "откатился" in msg and "No space" in msg

    asyncio.run(flow())
    assert git(host, "rev-parse", "HEAD") == old and (host / "main.py").read_text() == "v = 1\n"


def test_local_edits_do_not_block_update(repos, monkeypatch):
    up, host = repos
    (host / "main.py").write_text("правка прямо на хостинге\n")
    push(up, "main.py", "v = 2\n", "v2")

    async def flow():
        assert await gitupdate.check(host)
        assert (await gitupdate.apply(host))[0]

    asyncio.run(flow())
    assert (host / "main.py").read_text() == "v = 2\n"


def test_watch_returns_after_update(repos, monkeypatch):
    up, host = repos
    push(up, "main.py", "v = 2\n", "v2")
    sleeps = []

    async def sleep(sec):
        sleeps.append(sec)

    assert "→" in asyncio.run(gitupdate.watch(sleep=sleep, root=host))
    assert sleeps == [gitupdate.FIRST_CHECK_SEC]


def test_standby_restarts_on_update(monkeypatch):
    from bot import failover

    class Fo:
        on = True

        async def wait_turn(self, bot, on_wait=None):
            await asyncio.sleep(3600)

    async def watch():
        return "aaaaaaa → bbbbbbb"

    monkeypatch.setattr(gitupdate, "enabled", lambda *a, **k: True)
    monkeypatch.setattr(gitupdate, "watch", watch)
    assert asyncio.run(failover.standby("123:abc", Fo())) == "restart"


def test_standby_without_git_just_waits(monkeypatch):
    from bot import failover

    class Fo:
        on = True

        async def wait_turn(self, bot, on_wait=None):
            return None

    monkeypatch.setattr(gitupdate, "enabled", lambda *a, **k: False)
    assert asyncio.run(failover.standby("123:abc", Fo())) is None


def test_main_restarts_process_after_standby_update(monkeypatch):
    import main as main_mod

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("HOST_NAME", "wispbyte")
    restarted = []

    async def standby(token, fo):
        return "restart"

    monkeypatch.setattr(main_mod.failover, "standby", standby)
    monkeypatch.setenv("ALLOWED_USER_IDS", "6069246522")
    monkeypatch.delenv("FAILOVER", raising=False)
    monkeypatch.setattr(main_mod.gitupdate, "restart", lambda: restarted.append(1))
    monkeypatch.setattr(main_mod, "ArbitrageBot", lambda *a: pytest.fail("бот не должен стартовать"))
    main_mod.main()
    assert restarted == [1]


def test_update_command_on_backup_host(bot_env, monkeypatch):
    from tests.test_ai_flow import buttons, press
    from tests.test_telegram_flow import send

    b, session = bot_env
    monkeypatch.setattr(gitupdate, "enabled", lambda *a, **k: True)
    news = ["abc1234", None]

    async def check(root=None):
        return news.pop(0) if news else None

    async def apply(root=None):
        return True, "1111111 → abc1234"

    async def latest(_s, _u=None):
        return None

    monkeypatch.setattr(gitupdate, "check", check)
    monkeypatch.setattr(gitupdate, "apply", apply)
    from bot import updater
    monkeypatch.setattr(updater, "check", latest)

    async def flow():
        await send(b, "/update")
        assert "сама ставит обновления с GitHub" in session.sent[-1][1]
        assert "up:go" in buttons(session.markups[-1])
        await press(b, "up:go")
        assert b.restart and "обновилась с GitHub" in session.sent[-1][1]
        b.restart = False
        await press(b, "up:go")
        assert not b.restart and "новых изменений" in session.sent[-1][1]

    asyncio.run(flow())
