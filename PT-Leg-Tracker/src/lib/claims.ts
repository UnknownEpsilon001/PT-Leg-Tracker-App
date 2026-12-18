// คิวเซสชันที่ยังผูกกับรหัสผู้ป่วยไม่สำเร็จ เก็บไว้ลองใหม่ตอนบันทึกหรือซิงก์ครั้งถัดไป
// Queue of sessions whose claim has not landed yet, retried on the next save or sync.
// The server only lists claimed sessions for a patient, so a dropped claim would
// otherwise remove the session from that patient's history for good.
import { DeviceError, claimSession, type SessionScores } from './device'
import { loadJson, saveJson } from './storage'

const KEY = 'pendingClaims'

// Each entry keeps the patient code it was saved under: if the phone is
// re-registered to another patient, an old session must still be claimed for
// its own patient, never for whoever holds the phone at retry time.
// [TH] เก็บรหัสผู้ป่วยไว้กับแต่ละรายการ ถ้าเครื่องถูกลงทะเบียนใหม่ให้ผู้ป่วยคนอื่น
//      เซสชันเก่าต้องยังผูกกับผู้ป่วยเจ้าของเดิม ไม่ใช่คนที่ถือเครื่องตอนลองใหม่
interface PendingClaim {
  sessionId: string
  patientCode: string
  server?: string
  scores?: SessionScores
}

// Foreground sync and the save button can otherwise overwrite each other's queue.
let tail = Promise.resolve()
function serial<T>(work: () => Promise<T>) {
  const next = tail.then(work)
  tail = next.then(() => {}, () => {})
  return next
}
const endpoint = (url: string) => url.trim().replace(/\/+$/, '')

export function queueClaim(sessionId: string, patientCode: string, server?: string, scores?: SessionScores) {
  return serial(async () => {
    if (scores && !server) throw new Error('Missing feedback destination')
    const list = await loadJson<PendingClaim[]>(KEY, [])
    const destination = server ? endpoint(server) : undefined
    if (!list.some((c) => c.sessionId === sessionId && c.server === destination))
      await saveJson(KEY, [...list, { sessionId, patientCode, server: destination, scores }])
  })
}

export function clearPendingScores() {
  return serial(async () => {
    const list = await loadJson<PendingClaim[]>(KEY, [])
    await saveJson(KEY, list.filter((c) => !c.scores))
  })
}

export function flushClaims(serverUrl: string) {
  return serial(() => flush(endpoint(serverUrl)))
}

async function flush(serverUrl: string) {
  const list = await loadJson<PendingClaim[]>(KEY, [])
  if (list.length === 0) return true
  const left: PendingClaim[] = []
  for (const c of list) {
    if ((c.server && c.server !== serverUrl) || (c.scores && !c.server)) {
      left.push(c)
      continue
    }
    try {
      await claimSession(serverUrl, c.sessionId, c.patientCode, c.scores)
    } catch (e) {
      if (c.scores || !(e instanceof DeviceError && e.kind === 'not-found')) left.push(c)
    }
  }
  await saveJson(KEY, left)
  return !left.some((c) => c.scores && c.server === serverUrl)
}
