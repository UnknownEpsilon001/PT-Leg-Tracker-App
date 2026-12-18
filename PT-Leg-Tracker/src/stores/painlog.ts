// สโตร์เก็บบันทึกระดับความปวดก่อน/หลังของผู้ป่วย
// Pinia store for the patient's before/after pain logs.
import { ref } from 'vue'
import { defineStore } from 'pinia'
import type { PainLog } from '@/types'
import { clearPendingScores } from '@/lib/claims'
import { loadJson, saveJson } from '@/lib/storage'

const KEY = 'painlogs'

export const usePainLogStore = defineStore('painlog', () => {
  const painLogs = ref<PainLog[]>([])

  async function hydrate() {
    painLogs.value = await loadJson<PainLog[]>(KEY, [])
  }

  async function add(log: PainLog) {
    painLogs.value = [...painLogs.value, log]
    await saveJson(KEY, painLogs.value)
  }

  async function clear() {
    await clearPendingScores()
    painLogs.value = []
    await saveJson(KEY, [])
  }

  return { painLogs, hydrate, add, clear }
})
