// อัปเดต: ตรวจว่ามีแอปรุ่นใหม่ใน GitHub Releases ไหม และสั่งเซิร์ฟเวอร์อัปเดตตัวเองด้วยกุญแจแอดมิน
// Updates: check GitHub Releases for a newer app, and ask the server to update
// itself with the admin key (see server/app/admin.py).
import { App } from '@capacitor/app'
import { Capacitor, CapacitorHttp } from '@capacitor/core'
import { withAuth } from './auth'

// Asset names stay the same every release, so these always point at the newest.
// [TH] ชื่อไฟล์คงที่ทุกรีลีส ลิงก์ latest/download จึงชี้ไฟล์ล่าสุดเสมอ
const RELEASES = 'https://github.com/UnknownEpsilon001/PT-Leg-Tracker-App/releases/latest/download'
export const MANIFEST_URL = `${RELEASES}/manifest.json`
export const APK_URL = `${RELEASES}/med-flex.apk`

/** True when version a (like "1.2.3") is newer than b. Anything unparsable is never newer. */
// [TH] คืน true เมื่อเวอร์ชัน a ใหม่กว่า b ค่าที่อ่านไม่ออกถือว่าไม่ใหม่กว่า
export function isNewer(a: string, b: string): boolean {
  const parse = (v: string) => {
    const m = /^v?(\d+)\.(\d+)\.(\d+)$/.exec(v.trim())
    return m ? m.slice(1).map(Number) : null
  }
  const x = parse(a)
  const y = parse(b)
  if (!x || !y) return false
  for (let i = 0; i < 3; i++) {
    if (x[i] !== y[i]) return x[i]! > y[i]!
  }
  return false
}

/**
 * The newest release version when it is newer than this app, else null.
 * Android only, and never throws: no network or no release yet just means no offer.
 * The manifest is read through CapacitorHttp because GitHub's redirect to its
 * file host carries no CORS header, so a WebView fetch would be blocked.
 */
// [TH] คืนเวอร์ชันล่าสุดเมื่อใหม่กว่าแอปนี้ ไม่งั้นคืน null ทำงานเฉพาะ Android และไม่โยน error
//      อ่าน manifest ผ่าน CapacitorHttp เพราะการเปลี่ยนทางของ GitHub ไม่มีส่วนหัว CORS
export async function checkAppUpdate(): Promise<string | null> {
  if (!Capacitor.isNativePlatform()) return null
  try {
    const [{ version }, res] = await Promise.all([
      App.getInfo(),
      CapacitorHttp.get({ url: MANIFEST_URL, responseType: 'json' }),
    ])
    if (res.status !== 200) return null
    const data = typeof res.data === 'string' ? JSON.parse(res.data) : res.data
    const latest = typeof data?.version === 'string' ? data.version : ''
    return isNewer(latest, version) ? latest : null
  } catch (err) {
    console.info('[UPDATE] app check skipped', err)
    return null
  }
}

export interface ServerVersion {
  running: { version: string; commit: string; branch: string }
  latestRelease: string | null
  hasLatestRelease: boolean
  supervised: boolean
  pending: { ref: string } | null
  lastFailed: { ref: string } | null
}

// Thai text for each refusal the admin endpoints can give.
// [TH] ข้อความไทยสำหรับแต่ละกรณีที่เซิร์ฟเวอร์ปฏิเสธ
function refusal(status: number, detail: string): string {
  if (status === 401) return 'กุญแจแอดมินไม่ถูกต้อง'
  if (status === 409 && detail.includes('already')) return 'มีคำขออัปเดตรออยู่แล้ว'
  if (status === 409 && detail.includes('not on main')) return 'รีลีสล่าสุดยังไม่อยู่ใน main'
  if (status === 409) return 'เครื่องกำลังใช้งานอยู่ ลองใหม่หลังจบรอบ'
  if (status === 503 && detail.includes('ADMIN_TOKEN')) return 'เซิร์ฟเวอร์ยังไม่ได้ตั้ง ADMIN_TOKEN'
  if (status === 503) return 'เซิร์ฟเวอร์ไม่ได้เปิดผ่าน update-server.cmd จึงอัปเดตจากระยะไกลไม่ได้'
  return `เซิร์ฟเวอร์ตอบ ${status}`
}

async function admin(serverUrl: string, adminKey: string, path: string, init: RequestInit = {}) {
  const base = serverUrl.replace(/\/+$/, '')
  let res: Response
  try {
    res = await fetch(
      `${base}/api/admin/${path}`,
      withAuth({ ...init, headers: { ...init.headers, 'X-Admin-Key': adminKey.trim() } }),
    )
  } catch {
    throw new Error('เชื่อมต่อเซิร์ฟเวอร์ไม่ได้')
  }
  const body = await res.json().catch(() => ({}))
  if (!res.ok) throw new Error(refusal(res.status, String(body?.detail ?? '')))
  return body
}

/** Running build and newest release. Can take up to a minute: the server fetches tags first. */
// [TH] บิลด์ที่รันอยู่และรีลีสล่าสุด อาจใช้เวลาถึงหนึ่งนาที เพราะเซิร์ฟเวอร์ดึงแท็กก่อน
export function getServerVersion(serverUrl: string, adminKey: string): Promise<ServerVersion> {
  return admin(serverUrl, adminKey, 'version')
}

/** Ask the server to update to the newest main; it restarts itself within a few minutes. */
// [TH] สั่งเซิร์ฟเวอร์อัปเดตเป็น main ล่าสุด เซิร์ฟเวอร์จะรีสตาร์ทเองภายในไม่กี่นาที
export async function requestServerUpdate(serverUrl: string, adminKey: string): Promise<string> {
  const body = await admin(serverUrl, adminKey, 'update', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ target: 'main' }),
  })
  return String(body?.ref ?? 'main')
}
