<script setup lang="ts">
// หน้าแรก: ทักทายผู้ป่วย ปุ่มสี่เหลี่ยมใหญ่ 4 ช่อง (เริ่มออกกำลังกาย บันทึก ความรู้ วิธีใช้เครื่อง) และปุ่มตั้งค่า
// Home screen: greeting, four big tiles (exercise, records, knowledge, device guide) and settings.
import AppIcon from '@/components/AppIcon.vue'
import { useProfileStore } from '@/stores/profile'
import { useQuizStore } from '@/stores/quiz'
import { useSessionsStore } from '@/stores/sessions'
import { usePainLogStore } from '@/stores/painlog'
import { computed, onMounted, ref } from 'vue'
import { loadAppContent, type AppContent } from '@/lib/content'
import { buildRecordRows, dayLabel } from '@/lib/records'

const store = useProfileStore()
const quizStore = useQuizStore()
const sessions = useSessionsStore()
const painLogs = usePainLogStore()
const appContent = ref<AppContent | null>(null)
const contentError = ref(false)

const tiles = [
  { to: 'session', icon: 'play', label: 'เริ่มออกกำลังกาย', main: true },
  { to: 'records', icon: 'bar-chart', label: 'บันทึกของฉัน' },
  { to: 'knowledge', icon: 'book-open', label: 'ความรู้เรื่องเข่า' },
  { to: 'guide', icon: 'wrench', label: 'วิธีใช้เครื่อง' },
]

// The newest record, so the patient sees when they last exercised.
// [TH] บันทึกล่าสุด ให้ผู้ป่วยเห็นว่าออกกำลังกายครั้งล่าสุดเมื่อไร
const last = computed(() => {
  const rows = buildRecordRows(sessions.sessions, painLogs.painLogs)
  if (rows.length === 0) return null
  const r = rows.reduce((a, b) => (a.date > b.date ? a : b))
  const mins = r.durationSec !== null ? ` ${Math.round(r.durationSec / 60)} นาที` : ''
  return `ครั้งล่าสุด ${dayLabel(r.date)}${mins}`
})

onMounted(async () => {
  try {
    appContent.value = await loadAppContent()
  } catch {
    contentError.value = true
  }
})
</script>

<template>
  <main class="page">
    <p v-if="contentError" class="error">
      โหลดเนื้อหาไม่สำเร็จ กรุณาตรวจสอบ public/editable-content/README.md
    </p>
    <header class="brand">
      <img v-if="appContent" :src="appContent.logo" :alt="appContent.logoAlt" class="logo" />
      <img
        src="/editable-content/images/branding/inventor.png"
        alt="ตราสิ่งประดิษฐ์ของคนรุ่นใหม่ สำนักงานคณะกรรมการการอาชีวศึกษา"
        class="badge"
      />
      <span class="name" translate="no">Med-Flex <span class="model-name">Auto Smart</span></span>
      <button class="settings" aria-label="ตั้งค่า" @click="$router.push({ name: 'settings' })">
        <AppIcon name="settings" />
      </button>
    </header>

    <h1>สวัสดี คุณ{{ store.profile?.name }}</h1>
    <p v-if="appContent" class="sub">{{ appContent.homeSubtitle }}</p>

    <button
      v-if="!quizStore.hasTaken('pre')"
      class="quiz"
      @click="$router.push({ name: 'quiz', params: { quizId: 'pre' } })"
    >
      <AppIcon name="clipboard" />
      <span class="quiz-text">ทำแบบทดสอบก่อนใช้งาน</span>
      <span class="quiz-go">ทำเลย</span>
    </button>

    <nav class="tiles">
      <button
        v-for="t in tiles"
        :key="t.to"
        class="tile"
        :class="{ primary: t.main }"
        @click="$router.push({ name: t.to })"
      >
        <AppIcon :name="t.icon" />
        <span>{{ t.label }}</span>
      </button>
    </nav>

    <p v-if="last" class="last">{{ last }}</p>
  </main>
</template>

<style scoped>
.brand {
  display: flex;
  align-items: center;
  gap: 0.5rem;
  margin-bottom: 1rem;
}

.logo,
.badge {
  flex-shrink: 0;
  width: 2.5rem;
  height: 2.5rem;
  object-fit: contain;
}

.name {
  flex: 1;
  min-width: 0;
  font-weight: 600;
  font-size: 1.1rem;
  color: var(--c-primary-dark);
}

.model-name {
  white-space: nowrap;
}

.settings {
  flex-shrink: 0;
  width: 3rem;
  padding: 0;
  border-radius: 50%;
  color: var(--c-primary-dark);
  font-size: 1.2rem;
}

h1 {
  font-size: 1.6rem;
}

.sub {
  color: var(--c-muted);
  font-size: 0.9rem;
  margin-bottom: 1rem;
}

.quiz {
  width: 100%;
  justify-content: flex-start;
  gap: 0.6rem;
  margin-bottom: 1rem;
  border-color: transparent;
  background: var(--c-primary-wash);
  color: var(--c-primary-dark);
  font-weight: 500;
  font-size: 0.95rem;
  text-align: left;
}

.quiz-text {
  flex: 1;
}

.quiz-go {
  font-weight: 600;
  color: var(--c-primary);
}

/* [TH] ปุ่มสี่เหลี่ยมใหญ่ 2 x 2 ช่อง ช่องเริ่มออกกำลังกายเป็นสีเขียวทึบ */
/* Two-by-two big tiles; the start tile is filled teal. */
.tiles {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 0.6rem;
}

.tile {
  min-height: 8.5rem;
  flex-direction: column;
  align-items: flex-start;
  justify-content: space-between;
  padding: 0.9rem 0.8rem;
  border-radius: 1.1rem;
  font-size: 1.1rem;
  text-align: left;
  line-height: 1.3;
}

.tile :deep(.app-icon) {
  font-size: 1.6rem;
  color: var(--c-primary-dark);
}

.tile.primary :deep(.app-icon) {
  color: #fff;
}

.tile span {
  overflow-wrap: anywhere;
}

.last {
  margin-top: 0.75rem;
  color: var(--c-muted);
}
</style>
