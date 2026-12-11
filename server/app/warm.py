"""One Gemini Live session kept open and ready, so a wake word does not pay for the connect.

The session is entered, held and exited by a single owner task, so the connect
context manager never changes task. Only one is kept; it is replaced after each
use and after WARM_MAX_AGE_SEC (the time in its system instruction goes stale).

[TH] เก็บเซสชัน Gemini Live ไว้หนึ่งอัน เปิดรอไว้ก่อน คำปลุกจึงไม่ต้องรอเวลาเชื่อมต่อ
     งานเจ้าของเดียวเป็นคนเปิด ถือ และปิดเซสชัน ตัวจัดการเชื่อมต่อจึงไม่ข้ามงาน
"""

import asyncio
import logging
import os
import time

log = logging.getLogger("uvicorn.error")

CONNECT_TIMEOUT_SEC = 15
TICK_SEC = 5.0
BACKOFF_MAX_SEC = 120.0


def max_age() -> float:
    try:
        return float(os.environ.get("VOICE_WARM_AGE", "150"))
    except ValueError:
        return 150.0


def _alive(session) -> bool:
    state = getattr(getattr(session, "_ws", None), "state", None)
    return state is None or getattr(state, "name", "OPEN") == "OPEN"


class WarmPool:
    def __init__(self, connect):
        self._connect = connect  # () -> async context manager yielding a session
        self._slot = None  # (task, release Event, ready Future, born)
        self._keeper = None
        self._backoff = 0.0
        self._retry_at = 0.0

    def start(self) -> None:
        if self._keeper is None:
            self._keeper = asyncio.create_task(self._keep())

    async def close(self) -> None:
        if self._keeper:
            self._keeper.cancel()
            await asyncio.gather(self._keeper, return_exceptions=True)
            self._keeper = None
        await self._drop()

    async def _owner(self, ready: asyncio.Future, release: asyncio.Event) -> None:
        try:
            async with self._connect() as session:
                if not ready.done():
                    ready.set_result(session)
                await release.wait()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not ready.done():
                ready.set_exception(exc)
            else:
                log.info("[VOICE] warm session ended: %s", exc)

    def _open(self) -> None:
        loop = asyncio.get_running_loop()
        ready, release = loop.create_future(), asyncio.Event()
        task = asyncio.create_task(self._owner(ready, release))
        self._slot = (task, release, ready, time.monotonic())

    async def _drop(self) -> None:
        if not self._slot:
            return
        task, release, ready, _ = self._slot
        self._slot = None
        release.set()
        try:
            await asyncio.wait_for(task, 5)
        except Exception:
            task.cancel()
        if ready.done() and not ready.cancelled():
            ready.exception()  # mark retrieved

    async def take(self):
        """The warm session and a release() to call when done, or None."""
        slot = self._slot
        if not slot:
            return None
        task, release, ready, born = slot
        if not ready.done() or ready.exception() is not None:
            return None
        session = ready.result()
        if task.done() or time.monotonic() - born > max_age() or not _alive(session):
            log.info("[VOICE] warm session not usable, connecting fresh")
            await self._drop()
            return None
        self._slot = None  # the keeper opens the next one
        return session, release.set

    async def _keep(self) -> None:
        while True:
            try:
                slot = self._slot
                if slot:
                    task, _, ready, born = slot
                    failed = ready.done() and (ready.exception() is not None or task.done())
                    if failed or time.monotonic() - born > max_age():
                        if failed:
                            self._backoff = min(max(self._backoff * 2, 5.0), BACKOFF_MAX_SEC)
                            self._retry_at = time.monotonic() + self._backoff
                            log.info("[VOICE] warm session failed, retry in %.0f s", self._backoff)
                        await self._drop()
                    elif ready.done():
                        self._backoff = 0.0
                elif time.monotonic() >= self._retry_at:
                    self._open()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # the keeper must never die
                log.warning("[VOICE] warm keeper: %s", exc)
            await asyncio.sleep(TICK_SEC)
