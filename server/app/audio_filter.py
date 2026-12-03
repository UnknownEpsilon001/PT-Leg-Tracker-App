"""Optional high-pass filter for mic audio on its way to Gemini.

A second-order Butterworth high-pass cuts the low rumble a running motor puts
into the mic, below the range speech needs. It is not noise suppression: hiss
and voices pass through. The S3 does the real noise suppression; this is here
to compare against it. VOICE_SERVER_FILTER=1 in server/.env turns it on.

Each conversation gets its own HighPass, because the filter carries state from
one chunk to the next.

[TH] ตัวกรองความถี่สูงผ่าน (high-pass) แบบเลือกเปิดได้ สำหรับเสียงไมค์ก่อนส่งให้ Gemini
     ตัดเสียงหึ่งความถี่ต่ำจากมอเตอร์ซึ่งต่ำกว่าช่วงที่เสียงพูดใช้ ไม่ใช่การตัดเสียงรบกวน
     เสียงซ่าและเสียงคนอื่นยังผ่านได้ S3 เป็นตัวตัดเสียงรบกวนจริง ตัวนี้มีไว้เทียบ
     เปิดด้วย VOICE_SERVER_FILTER=1 ใน server/.env แต่ละบทสนทนาใช้ตัวกรองของตัวเอง
     เพราะตัวกรองจำค่าจากก้อนก่อนหน้า
"""

import math
import os
import sys
from array import array

CUTOFF_HZ = 120.0


def enabled() -> bool:
    return os.environ.get("VOICE_SERVER_FILTER") == "1"


class HighPass:
    """16-bit mono PCM in, same length out. Feed it whole samples only."""

    def __init__(self, rate: int = 16000, cutoff: float = CUTOFF_HZ):
        # RBJ audio EQ cookbook high-pass, Q = 1/sqrt(2) (Butterworth).
        w0 = 2 * math.pi * cutoff / rate
        cos_w0 = math.cos(w0)
        alpha = math.sin(w0) / math.sqrt(2)
        a0 = 1 + alpha
        self.b0 = (1 + cos_w0) / 2 / a0
        self.b1 = -(1 + cos_w0) / a0
        self.b2 = self.b0
        self.a1 = -2 * cos_w0 / a0
        self.a2 = (1 - alpha) / a0
        self.z1 = self.z2 = 0.0

    def process(self, pcm: bytes) -> bytes:
        samples = array("h", pcm)
        if sys.byteorder == "big":
            samples.byteswap()
        b0, b1, b2, a1, a2 = self.b0, self.b1, self.b2, self.a1, self.a2
        z1, z2 = self.z1, self.z2
        for i, x in enumerate(samples):
            y = b0 * x + z1  # direct form II transposed
            z1 = b1 * x - a1 * y + z2
            z2 = b2 * x - a2 * y
            samples[i] = max(-32768, min(32767, round(y)))
        self.z1, self.z2 = z1, z2
        if sys.byteorder == "big":
            samples.byteswap()
        return samples.tobytes()
