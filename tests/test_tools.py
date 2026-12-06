from saugstube import db, tools


async def test_run_passes_args_without_shell():
    rc, out = await tools.run("printf", "%s|", "-abc", "a b; rm -rf /")
    assert rc == 0 and out == "-abc|a b; rm -rf /|"


async def test_ensure_ytdlp_records_version(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(tools.settings, "venv_dir", tmp_path / "venv")
    (tmp_path / "venv" / "bin").mkdir(parents=True)
    (tmp_path / "venv" / "bin" / "python").touch()

    async def fake_run(*args, timeout=600):
        calls.append(args)
        if "pip" in args:
            (tmp_path / "venv" / "bin" / "yt-dlp").touch()
            return 0, ""
        return 0, "2026.10.31\n"

    monkeypatch.setattr(tools, "run", fake_run)
    db.kv_set("ytdlp_version", "2026.01.01")
    assert await tools.ensure_ytdlp() == "2026.10.31"
    assert any("pip" in c for c in calls)
    assert db.kv_get("ytdlp_version") == "2026.10.31"
    assert any("2026.01.01 → 2026.10.31" in e["text"] for e in db.recent_events())
    calls.clear()
    await tools.ensure_ytdlp()                 # vorhanden, kein Update gewuenscht: kein pip
    assert not any("pip" in c for c in calls)


def test_image_tools_shape():
    names = [t["name"] for t in tools.image_tools()]
    assert names == ["ffmpeg", "fpcalc", "node"]
