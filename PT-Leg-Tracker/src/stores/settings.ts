// สโตร์เก็บค่าตั้งค่าของแอป (ฟอนต์ใหญ่ เซิร์ฟเวอร์ รหัสอุปกรณ์ การเตือน) พร้อมค่าตั้งต้น
// Pinia store for app settings, with defaults merged over any saved partial.
import { ref } from 'vue'
import { defineStore } from 'pinia'
import type { Settings } from '@/types'
import { loadJson, saveJson } from '@/lib/storage'
import { setApiToken } from '@/lib/auth'

const KEY = 'settings'
// [TH] ค่าตั้งต้น ใช้เมื่อยังไม่เคยบันทึก หรือเติมฟิลด์ที่ขาดจากข้อมูลเดิม
export const DEFAULTS: Settings = {
  fontLarge: false,
  // Set the LAN or Cloudflare URL in Settings.
  // [TH] ใส่ URL ในเครือข่ายท้องถิ่นหรือ Cloudflare ที่หน้าตั้งค่า
  serverUrl: '',
  deviceCode: 'default',
  apiToken: '',
  lastSync: null,
  alarmEnabled: false,
  alarmTime: '09:00',
}

export const useSettingsStore = defineStore('settings', () => {
  const settings = ref<Settings>({ ...DEFAULTS })

  async function hydrate() {
    const saved = await loadJson<Partial<Settings>>(KEY, {})
    if (typeof saved.serverUrl !== 'string') delete saved.serverUrl
    settings.value = { ...DEFAULTS, ...saved }
    setApiToken(settings.value.apiToken)
  }

  async function update(patch: Partial<Settings>) {
    settings.value = { ...settings.value, ...patch }
    setApiToken(settings.value.apiToken)
    await saveJson(KEY, settings.value)
  }

  return { settings, hydrate, update }
})
