"""Token check for requests that arrive through the Cloudflare tunnel.

The server can start the motor and has no user accounts. On the LAN that is
the accepted trust model (the ESP32 talks plain HTTP from the same Wi-Fi). A
Cloudflare tunnel puts it on the public internet, so anything that came through
the tunnel must carry API_TOKEN from server/.env, as "Authorization: Bearer ..."
or as ?token=... (the only way a WebSocket from a browser can send one).

cloudflared adds CF-Connecting-IP to every request it forwards, and a client on
the internet cannot remove it, so that header is what marks tunnel traffic.
With no API_TOKEN set, tunnel traffic is refused outright: fail closed.

[TH] ตรวจโทเคนของคำขอที่มาทาง Cloudflare tunnel
     เซิร์ฟเวอร์สั่งมอเตอร์ได้และไม่มีบัญชีผู้ใช้ บน LAN ถือว่าเชื่อถือได้ (ESP32 คุยแบบ HTTP ธรรมดาในวง Wi-Fi เดียวกัน)
     แต่ tunnel ทำให้เซิร์ฟเวอร์อยู่บนอินเทอร์เน็ตสาธารณะ คำขอที่มาทาง tunnel จึงต้องมี API_TOKEN จาก server/.env
     แนบมาเป็น "Authorization: Bearer ..." หรือ ?token=... (ทางเดียวที่ WebSocket จากเบราว์เซอร์ส่งได้)
     cloudflared ใส่ส่วนหัว CF-Connecting-IP ให้ทุกคำขอที่ส่งต่อ และคนบนอินเทอร์เน็ตลบออกไม่ได้
     ถ้าไม่ได้ตั้ง API_TOKEN จะปฏิเสธคำขอจาก tunnel ทั้งหมด
"""

import logging
import os
import secrets
from collections.abc import Mapping

TUNNEL_HEADER = "cf-connecting-ip"


def via_tunnel(headers: Mapping[str, str]) -> bool:
    return TUNNEL_HEADER in headers


def authorized(headers: Mapping[str, str], query: Mapping[str, str]) -> bool:
    """True for LAN traffic, and for tunnel traffic carrying the right token."""
    if not via_tunnel(headers):
        return True
    expected = os.environ.get("API_TOKEN", "")
    if not expected:
        return False
    auth = headers.get("authorization", "")
    given = auth[7:] if auth.lower().startswith("bearer ") else query.get("token", "")
    return secrets.compare_digest(given.encode(), expected.encode())


class _RequestQueryFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # Uvicorn includes the query in HTTP and WebSocket request paths.
        if isinstance(record.args, tuple):
            record.args = tuple(
                value.partition("?")[0] if isinstance(value, str) and value.startswith("/") else value
                for value in record.args
            )
        return True


_query_filter = _RequestQueryFilter()


def hide_request_queries() -> None:
    for name in ("uvicorn.access", "uvicorn.error"):
        logging.getLogger(name).addFilter(_query_filter)
