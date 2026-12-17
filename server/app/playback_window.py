"""Bound outstanding PCM by frames actually retired by an opted-in S3."""
import asyncio

# PCM16 mono, 24 kHz. Keep headroom in the S3's four-second ring.
BYTES_PER_MS = 48
WINDOW_MS = 3800
# Limit unacknowledged traffic to the legacy one-second lead.
IN_FLIGHT_BYTES = 1000 * BYTES_PER_MS
WINDOW_BYTES = WINDOW_MS * BYTES_PER_MS


class PlaybackWindow:
    def __init__(self, sequence):
        self.sequence = sequence
        self.sent = self.received = self.retired = 0
        self.changed = asyncio.Event()

    def acknowledge(self, message):
        n = message.get("bytes")
        seq = message.get("seq")
        rx = message.get("rx")
        if (type(seq) is int and seq == self.sequence and type(n) is int
                and type(rx) is int and n % 2 == rx % 2 == 0
                and self.retired <= n <= rx <= self.sent and rx >= self.received
                and (n > self.retired or rx > self.received)):
            self.received = rx
            self.retired = n
            self.changed.set()

    async def reserve(self, size, stale):
        # WebSocket preserves order, so count in-flight data too. Only the
        # PCM sender waits. Stop commands and mic processing remain independent.
        while (self.sent - self.retired + size > WINDOW_BYTES
               or self.sent - self.received + size > IN_FLIGHT_BYTES):
            if stale():
                return False
            self.changed.clear()
            await asyncio.wait_for(self.changed.wait(), timeout=8)
        if stale():
            return False
        self.sent += size
        return True
