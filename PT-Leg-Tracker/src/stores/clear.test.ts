// ทดสอบ clear() ของสโตร์ข้อมูลผู้ป่วย: ใช้ตอนเปลี่ยนรหัสผู้ป่วยบนโทรศัพท์เครื่องเดียวกัน
// clear() on the patient stores: used when the patient code changes on a shared phone.
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'

const saved = new Map<string, string>()
vi.mock('@capacitor/preferences', () => ({
  Preferences: {
    get: async ({ key }: { key: string }) => ({ value: saved.get(key) ?? null }),
    set: async ({ key, value }: { key: string; value: string }) => void saved.set(key, value),
  },
}))

import { usePainLogStore } from './painlog'
import { useQuizStore } from './quiz'
import { useSessionsStore } from './sessions'

describe('patient stores clear', () => {
  beforeEach(() => {
    saved.clear()
    setActivePinia(createPinia())
  })

  it('empties memory and storage so a new patient starts clean', async () => {
    const pain = usePainLogStore()
    await pain.add({ sessionId: 's', recordedAt: 't', painBefore: 3, painAfter: 2 })
    await useSessionsStore().clear()
    await useQuizStore().clear()
    await pain.clear()
    expect(pain.painLogs).toEqual([])
    expect(saved.get('painlog')).toBeUndefined()
    expect(saved.get('painlogs')).toBe('[]')
    const fresh = usePainLogStore()
    await fresh.hydrate()
    expect(fresh.painLogs).toEqual([])
  })
})
