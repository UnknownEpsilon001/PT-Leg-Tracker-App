<script setup lang="ts">
// คอมโพเนนต์ราก: แถบหัวเรื่องพร้อมปุ่มย้อนกลับ, สลับโหมดตัวอักษรใหญ่, และแสดงหน้าตาม router
// Root component: top bar with back button, large-font toggle, and the router outlet.
import { onMounted, ref, watchEffect } from 'vue'
import { RouterView, useRoute, useRouter } from 'vue-router'
import { useSettingsStore } from '@/stores/settings'
import AppIcon from '@/components/AppIcon.vue'
import VoiceAssistant from '@/components/VoiceAssistant.vue'
import { APK_URL, checkAppUpdate } from '@/lib/update'

const route = useRoute()
const router = useRouter()
const settings = useSettingsStore()

// [TH] เปิด/ปิดคลาส font-large ที่ระดับราก ตามการตั้งค่าตัวอักษรใหญ่
watchEffect(() => {
  document.documentElement.classList.toggle('font-large', settings.settings.fontLarge)
})

// Once per launch: offer the newer APK from GitHub Releases. "Later" hides it
// until the next launch. Android still asks the user before installing.
// [TH] ตรวจครั้งเดียวต่อการเปิดแอป ถ้ามีรุ่นใหม่ใน GitHub Releases ให้เสนอดาวน์โหลด APK
//      "ภายหลัง" ซ่อนจนเปิดแอปครั้งถัดไป Android ยังถามผู้ใช้ก่อนติดตั้งเสมอ
const newVersion = ref<string | null>(null)
onMounted(async () => {
  newVersion.value = await checkAppUpdate()
})

function downloadApk() {
  // An outside URL leaves the WebView: Capacitor hands it to the browser,
  // which downloads the APK.
  // [TH] ลิงก์ภายนอกจะถูกส่งให้เบราว์เซอร์ของเครื่องเปิด ซึ่งจะดาวน์โหลด APK ให้
  window.location.href = APK_URL
  newVersion.value = null
}
</script>

<template>
  <div>
    <header class="topbar" v-if="route.name !== 'home' && route.name !== 'setup'">
      <button class="back" @click="router.back()" aria-label="ย้อนกลับ">
        <AppIcon name="chevron-left" /> กลับ
      </button>
      <h1>{{ route.meta.title ?? '' }}</h1>
    </header>
    <div v-if="newVersion" class="update card" role="status">
      <p>มีแอปรุ่นใหม่ {{ newVersion }}</p>
      <button class="primary" @click="downloadApk"><AppIcon name="refresh" /> ดาวน์โหลด</button>
      <button @click="newVersion = null">ภายหลัง</button>
    </div>
    <RouterView v-slot="{ Component }">
      <Transition name="page" mode="out-in">
        <component :is="Component" />
      </Transition>
    </RouterView>
    <VoiceAssistant />
  </div>
</template>

<style scoped>
.update {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.5rem;
  margin: 0.75rem 1rem 0;
  background: var(--c-primary-wash);
}

.update p {
  flex: 1 1 100%;
  font-weight: 600;
}

.topbar {
  position: sticky;
  top: 0;
  z-index: 10;
  display: flex;
  align-items: center;
  gap: 0.75rem;
  padding: 0.5rem 1rem 0.5rem 0.5rem;
  background: var(--c-card);
  border-bottom: 1px solid var(--c-border);
}

.topbar h1 {
  font-size: 1.15rem;
  font-weight: 600;
  overflow-wrap: anywhere;
}

.back {
  flex-shrink: 0;
  background: transparent;
  border-color: transparent;
  color: var(--c-primary-dark);
  padding: 0.5rem 0.5rem 0.5rem 0.25rem;
}
</style>
