// จุดเริ่มต้นของแอป: โหลดฟอนต์/สไตล์, สร้าง Vue + Pinia, โหลดข้อมูลจากที่เก็บ, ต่อ router แล้ว mount
// App entry point: fonts/styles, create Vue + Pinia, hydrate stores, wire router, mount.
import '@fontsource/kanit/400.css'
import '@fontsource/kanit/600.css'
import '@fontsource/kanit/700.css'
import './assets/main.css'

import { createApp } from 'vue'
import { createPinia } from 'pinia'
import { App as CapacitorApp } from '@capacitor/app'

import App from './App.vue'
import router from './router'
import { useProfileStore } from './stores/profile'
import { useSessionsStore } from './stores/sessions'
import { useQuizStore } from './stores/quiz'
import { usePainLogStore } from './stores/painlog'
import { useSettingsStore } from './stores/settings'
import { syncNow } from './lib/api'
import { flushClaims } from './lib/claims'
import { syncAlarmFromSettings } from './lib/alarm'

console.info(
  `[BUILD] app v${__BUILD_ID__.version} commit=${__BUILD_ID__.commit} branch=${__BUILD_ID__.branch} built=${__BUILD_ID__.built}`,
)
router.afterEach((to) => console.info(`[ROUTE] ${String(to.name)}`))

const app = createApp(App)
app.use(createPinia())

const profileStore = useProfileStore()
await profileStore.hydrate()

await useSessionsStore().hydrate()

await useQuizStore().hydrate()

await usePainLogStore().hydrate()

const settingsStore = useSettingsStore()
await settingsStore.hydrate()

app.use(router)
app.mount('#app')

// [TH] ปุ่มย้อนกลับของ Android: ที่หน้าแรก/ลงทะเบียนให้ย่อแอป หน้าอื่นให้ถอยกลับ
void CapacitorApp.addListener('backButton', () => {
  const name = router.currentRoute.value.name
  if (name === 'home' || name === 'setup') void CapacitorApp.minimizeApp()
  else router.back()
})

void syncNow() // background; silent on failure — ซิงก์เบื้องหลัง ล้มเหลวก็เงียบ
window.addEventListener('online', () => {
  const url = settingsStore.settings.serverUrl.trim()
  if (url && profileStore.profile?.patientCode) void flushClaims(url).catch(() => {})
})
void syncAlarmFromSettings(settingsStore.settings)  // ตั้งการเตือนใหม่จากค่าที่บันทึกไว้
