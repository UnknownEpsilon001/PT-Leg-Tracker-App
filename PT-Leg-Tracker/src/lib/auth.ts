// โทเคนเซิร์ฟเวอร์: ต้องใช้เมื่อเข้าเซิร์ฟเวอร์ผ่าน Cloudflare tunnel (ดู server/app/auth.py)
// Server token, needed when the server is reached through a Cloudflare tunnel
// (see server/app/auth.py). The settings store sets it; every request reads it.

let token = ''

export function setApiToken(value: string): void {
  token = value.trim()
}

/** init with "Authorization: Bearer <token>" added, when a token is set. */
export function withAuth(init: RequestInit = {}): RequestInit {
  if (!token) return init
  const headers = new Headers(init.headers)
  headers.set('Authorization', `Bearer ${token}`)
  return { ...init, headers }
}
