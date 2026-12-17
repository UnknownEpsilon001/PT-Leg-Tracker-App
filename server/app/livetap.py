# [TH] ส่งเสียงสดของบอร์ดให้ผู้ดูแลฟังแบบเรียลไทม์ผ่าน /api/admin/listen ต้องใช้กุญแจแอดมิน
# Live tap: an admin can listen to a device's voice conversation as it happens.
# Three streams: "in" is the board's mic as received, "sent" is what goes to Gemini
# after the server filter, "out" is the AI reply sent back to the board. Nothing is
# stored; with no listener connected, publish() is a dict lookup and returns.
import asyncio

RATES = {"in": 16000, "sent": 16000, "out": 24000}
_taps: dict[tuple[str, str], set[asyncio.Queue]] = {}


def subscribe(device: str, kind: str, preview=False) -> asyncio.Queue:
    q: asyncio.Queue = asyncio.Queue(maxsize=200)
    _taps.setdefault((device, kind), set()).add(q)
    if preview:
        _taps.setdefault((device, "watch-" + kind), set()).add(q)
    return q


def unsubscribe(device: str, kind: str, q: asyncio.Queue) -> None:
    taps = _taps.get((device, kind))
    if taps:
        taps.discard(q)
        if not taps:
            _taps.pop((device, kind), None)


def publish_watch(device: str, pcm: bytes) -> None:
    # Separate opt-in subscription, never delivered to normal conversation taps.
    for stream in ("in", "sent"):
        publish(device, "watch-" + stream, (pcm,))


def publish(device: str, kind: str, pcm: bytes | tuple | dict) -> None:
    for q in _taps.get((device, kind), ()):
        try:
            q.put_nowait(pcm)
        except asyncio.QueueFull:
            # Never stall the device. Do not join unrelated text across a gap.
            if kind == "text":
                while not q.empty():
                    q.get_nowait()
                q.put_nowait({"type": "gap"})
                q.put_nowait(pcm)
