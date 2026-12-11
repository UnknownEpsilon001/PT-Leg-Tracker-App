import asyncio
from contextlib import asynccontextmanager

from app import warm


def make_connect(log, fail=False):
    @asynccontextmanager
    async def connect():
        if fail:
            raise RuntimeError("no quota")
        s = {"id": len(log)}
        log.append(("open", s["id"]))
        try:
            yield s
        finally:
            log.append(("close", s["id"]))

    return connect


async def settle():
    for _ in range(5):
        await asyncio.sleep(0)


def test_take_gives_the_open_session_and_release_closes_it(monkeypatch):
    async def run():
        log = []
        pool = warm.WarmPool(make_connect(log))
        pool._open()
        await settle()
        session, release = await pool.take()
        assert session == {"id": 0}
        assert pool._slot is None  # the keeper fills the next one
        release()
        await settle()
        return log

    assert asyncio.run(run()) == [("open", 0), ("close", 0)]


def test_take_with_nothing_warm_returns_none():
    async def run():
        return await warm.WarmPool(make_connect([])).take()

    assert asyncio.run(run()) is None


def test_expired_session_is_dropped_not_used(monkeypatch):
    async def run():
        log = []
        monkeypatch.setenv("VOICE_WARM_AGE", "0")
        pool = warm.WarmPool(make_connect(log))
        pool._open()
        await settle()
        await asyncio.sleep(0.01)
        got = await pool.take()
        await settle()
        return got, log

    got, log = asyncio.run(run())
    assert got is None
    assert log == [("open", 0), ("close", 0)]


def test_dead_socket_is_not_used():
    class Dead:
        class _ws:
            class state:
                name = "CLOSED"

    @asynccontextmanager
    async def connect():
        yield Dead()

    async def run():
        pool = warm.WarmPool(connect)
        pool._open()
        await settle()
        return await pool.take()

    assert asyncio.run(run()) is None


def test_failed_connect_backs_off_and_never_raises(monkeypatch):
    monkeypatch.setattr(warm, "TICK_SEC", 0.01)

    async def run():
        pool = warm.WarmPool(make_connect([], fail=True))
        pool.start()
        await asyncio.sleep(0.2)
        backoff = pool._backoff
        got = await pool.take()
        await pool.close()
        return backoff, got

    backoff, got = asyncio.run(run())
    assert backoff >= 5.0  # waits instead of retrying every tick
    assert got is None


def test_keeper_refills_after_take(monkeypatch):
    monkeypatch.setattr(warm, "TICK_SEC", 0.01)

    async def run():
        log = []
        pool = warm.WarmPool(make_connect(log))
        pool.start()
        await asyncio.sleep(0.1)
        first = await pool.take()
        await asyncio.sleep(0.1)
        second = await pool.take()
        await pool.close()
        return first, second

    first, second = asyncio.run(run())
    assert first[0]["id"] == 0 and second[0]["id"] == 1
