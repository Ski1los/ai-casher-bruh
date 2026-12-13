"""Зависимости влезают в маленький запасной хостинг (Wispbyte: 1 ГБ диска), а Render по-прежнему ставит ffmpeg."""
import os
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


def _pkgs(name):
    out = []
    for line in (ROOT / name).read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            out.append(line.lower())
    return out


def test_heavy_ffmpeg_not_in_main_requirements():
    # imageio-ffmpeg = 68 МБ скачать + ~165 МБ на диске → на Wispbyte «No space left on device» и вечный перезапуск
    assert not any(p.startswith("imageio") for p in _pkgs("requirements.txt"))
    assert any(p.startswith("imageio-ffmpeg") for p in _pkgs("requirements-video.txt"))


def test_render_free_tier_skips_optional_video_extras():
    cfg = yaml.safe_load((ROOT / "render.yaml").read_text(encoding="utf-8"))
    build = cfg["services"][0]["buildCommand"]
    assert "-r requirements.txt" in build
    assert "-r requirements-video.txt" not in build


def test_wispbyte_hook_never_blocks_start(tmp_path):
    # панель делает `sh .wispbyte/deploy.sh || exit 1` — хук обязан завершаться успешно
    home = tmp_path / "home"
    (home / ".cache" / "pip" / "http").mkdir(parents=True)
    (home / ".cache" / "pip" / "http" / "junk").write_bytes(b"x" * 1024)
    r = subprocess.run(["sh", str(ROOT / ".wispbyte" / "deploy.sh")], env={"HOME": str(home), "PATH": os.environ.get("PATH", "")},
                       capture_output=True, timeout=30)
    assert r.returncode == 0
    assert not (home / ".cache" / "pip").exists()
