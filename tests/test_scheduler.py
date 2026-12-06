import asyncio

from saugstube import db, scheduler


async def _wait_done(name, timeout=3.0):
    for _ in range(int(timeout / 0.02)):
        if not scheduler.is_running(name) and db.one("SELECT status FROM jobs WHERE name=?", (name,))["status"] != "running":
            return db.one("SELECT * FROM jobs WHERE name=?", (name,))
        await asyncio.sleep(0.02)
    raise AssertionError("Aufgabe wurde nicht fertig")


async def test_run_ok_and_error():
    async def good(ctx):
        ctx.progress(0.5, "halb")
        return "fertig"

    async def bad(ctx):
        raise ValueError("kaputt")

    j1 = scheduler.register(scheduler.Job("t-good", "Gut", good))
    j2 = scheduler.register(scheduler.Job("t-bad", "Schlecht", bad))
    assert await scheduler.run(j1) == "ok"
    assert db.one("SELECT message FROM jobs WHERE name='t-good'")["message"] == "fertig"
    assert await scheduler.run(j2) == "error"
    row = db.one("SELECT * FROM jobs WHERE name='t-bad'")
    assert "kaputt" in row["message"]
    assert any("Schlecht" in e["text"] for e in db.recent_events())


async def test_trigger_and_cancel():
    started = asyncio.Event()

    async def slow(ctx):
        started.set()
        await asyncio.sleep(30)
        return "nie"

    job = scheduler.register(scheduler.Job("t-slow", "Langsam", slow))
    tasks = []
    job._wake = asyncio.Event()
    tasks.append(asyncio.create_task(scheduler._loop(job)))
    assert scheduler.trigger("t-slow")
    await asyncio.wait_for(started.wait(), 2)
    assert scheduler.is_running("t-slow") and not scheduler.trigger("t-slow")
    assert scheduler.cancel("t-slow")
    row = await _wait_done("t-slow")
    assert row["status"] == "cancelled" and row["next_run"] is None
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def test_interval_schedules_next_run():
    async def quick(ctx):
        return "ok"

    job = scheduler.register(scheduler.Job("t-int", "Intervall", quick, every=3600, at_start=True))
    job._wake = asyncio.Event()
    task = asyncio.create_task(scheduler._loop(job))
    row = await _wait_done("t-int")
    await asyncio.sleep(0.05)
    row = db.one("SELECT * FROM jobs WHERE name='t-int'")
    assert row["status"] == "ok" and row["next_run"]
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
