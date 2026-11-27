// รวมเซสชันจากเครื่องกับบันทึกระดับความปวดของผู้ใช้ ให้เป็นแถวข้อมูลสำหรับหน้าประวัติ
// Combine device sessions with the user's pain logs into rows for the records view.
import type { PainLog, Session } from '@/types'

export interface RecordRow {
  id: string
  date: string
  durationSec: number | null
  painBefore?: number
  painAfter?: number
  source: 'device' | 'manual'
}

/** Merge device sessions and app pain logs into display rows (unsorted). */
// [TH] รวมเซสชันกับบันทึกความปวดเป็นแถวสำหรับแสดง (ยังไม่เรียงลำดับ)
export function buildRecordRows(sessions: Session[], painLogs: PainLog[]): RecordRow[] {
  // First-wins: only the earliest log for a given sessionId is eligible to merge.
  // [TH] ตัวแรกชนะ: ต่อหนึ่ง sessionId ใช้เฉพาะบันทึกความปวดอันแรกสุดในการจับคู่
  const byId = new Map<string, PainLog>()
  for (const log of painLogs) {
    if (log.sessionId && !byId.has(log.sessionId)) byId.set(log.sessionId, log)
  }
  // Track consumed logs by identity so extra logs sharing a matched sessionId
  // (or any log not actually merged) still surface as standalone rows.
  // [TH] จำบันทึกที่ถูกใช้ไปแล้ว เพื่อให้บันทึกที่เหลือ (ไม่ถูกจับคู่) ยังโผล่เป็นแถวเดี่ยวของตัวเอง
  const consumed = new Set<PainLog>()
  const rows: RecordRow[] = sessions.map((s) => {
    const log = byId.get(s.id)
    if (log) consumed.add(log)
    return {
      id: s.id,
      date: s.date,
      durationSec: s.durationSec,
      painBefore: log?.painBefore ?? s.painBefore,
      painAfter: log?.painAfter ?? s.painAfter,
      source: s.source,
    }
  })
  for (const [index, log] of painLogs.entries()) {
    if (consumed.has(log)) continue
    rows.push({
      id: `pain-${log.recordedAt}-${index}`,
      date: log.recordedAt,
      durationSec: null,
      painBefore: log.painBefore,
      painAfter: log.painAfter,
      source: 'manual',
    })
  }
  return rows
}

const DAY_MS = 24 * 3600 * 1000

// Midnight of the phone's own calendar day, so "today" means the patient's today.
// [TH] เที่ยงคืนของวันตามเวลาเครื่อง "วันนี้" จะได้ตรงกับวันของผู้ป่วย
function startOfDay(d: Date): number {
  return new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime()
}

/** วันนี้ / เมื่อวาน, else a short Thai date. */
// [TH] คืนคำว่า "วันนี้" หรือ "เมื่อวาน" ถ้าไม่ใช่ ใช้วันที่แบบสั้นภาษาไทย
export function dayLabel(iso: string, now = new Date()): string {
  const days = Math.round((startOfDay(now) - startOfDay(new Date(iso))) / DAY_MS)
  if (days === 0) return 'วันนี้'
  if (days === 1) return 'เมื่อวาน'
  return new Date(iso).toLocaleDateString('th-TH', { day: 'numeric', month: 'short' })
}

/** Monday-first flags for this calendar week: true where any row falls on that day. */
// [TH] สัปดาห์นี้ (เริ่มวันจันทร์) วันไหนมีบันทึกอย่างน้อยหนึ่งรายการ
export function weekDone(rows: RecordRow[], now = new Date()): boolean[] {
  const monday = startOfDay(now) - ((now.getDay() + 6) % 7) * DAY_MS
  const done = Array<boolean>(7).fill(false)
  for (const r of rows) {
    const i = Math.round((startOfDay(new Date(r.date)) - monday) / DAY_MS)
    if (i >= 0 && i < 7) done[i] = true
  }
  return done
}
