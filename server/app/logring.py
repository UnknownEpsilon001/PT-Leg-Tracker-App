# [TH] เก็บบรรทัดบันทึกล่าสุดของเซิร์ฟเวอร์ไว้ในหน่วยความจำ เพื่ออ่านจากระยะไกลผ่าน /api/admin/logs
# Keeps the newest server log lines in memory so an admin can read them remotely.
# Lines are already query-redacted (QueryRedactor runs on the logger before handlers).
import logging
from collections import deque

MAX_LINES = 1000


class LogRing(logging.Handler):
    def __init__(self, maxlen: int = MAX_LINES):
        super().__init__()
        self.lines: deque[str] = deque(maxlen=maxlen)
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.lines.append(self.format(record))
        except Exception:
            pass

    def tail(self, n: int) -> list[str]:
        return list(self.lines)[-max(1, min(n, MAX_LINES)):]


RING = LogRing()


def install() -> None:
    for name in ("uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(name)
        if RING not in logger.handlers:
            logger.addHandler(RING)
