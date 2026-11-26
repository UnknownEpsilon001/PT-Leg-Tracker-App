<script setup lang="ts">
// หน้าบันทึกของฉัน: รวมเซสชันกับบันทึกความปวดเป็นตาราง พร้อมกราฟแนวโน้ม
// Records screen: sessions + pain logs as a table, with a trend chart.
import { computed, onMounted, ref } from 'vue'
import AppIcon from '@/components/AppIcon.vue'
import TrendChart from '@/components/TrendChart.vue'
import { getPainReports } from '@/lib/device'
import { buildRecordRows } from '@/lib/records'
import { usePainLogStore } from '@/stores/painlog'
import { useSessionsStore } from '@/stores/sessions'
import { useSettingsStore } from '@/stores/settings'
import type { PainReport } from '@/types'

const store = useSessionsStore()
const painLogStore = usePainLogStore()
const settings = useSettingsStore()

// Pain the patient told the AI assistant about, read from the server for this
// machine. Shown only when a server and device code are set.
// [TH] อาการเจ็บที่ผู้ป่วยแจ้งผู้ช่วย AI อ่านจากเซิร์ฟเวอร์ของเครื่องนี้ แสดงเมื่อตั้งเซิร์ฟเวอร์และรหัสเครื่องแล้ว
const hasServer = computed(
  () => !!settings.settings.serverUrl.trim() && !!settings.settings.deviceCode.trim(),
)
const reports = ref<PainReport[] | null>(null) // null = not loaded yet
const reportsFailed = ref(false)

onMounted(async () => {
  if (!hasServer.value) return
  try {
    reports.value = await getPainReports(settings.settings.serverUrl, settings.settings.deviceCode)
  } catch {
    reportsFailed.value = true
  }
})

function fmtDateTime(iso: string) {
  return new Date(iso).toLocaleString('th-TH', {
    day: 'numeric',
    month: 'short',
    hour: '2-digit',
    minute: '2-digit',
  })
}

const rows = computed(() => buildRecordRows(store.sessions, painLogStore.painLogs))

const sorted = computed(() => [...rows.value].sort((a, b) => b.date.localeCompare(a.date)))

const painPoints = computed(() =>
  [...rows.value]
    .filter((r) => r.painAfter !== undefined)
    .sort((a, b) => a.date.localeCompare(b.date))
    .slice(-10)
    .map((r) => ({ label: localMonthDay(r.date), value: r.painAfter as number })),
)

// MM-DD on the phone's own calendar; slicing the ISO string gave the UTC day,
// a day early for anything logged before 07:00 in Thailand
// [TH] เดือน-วัน ตามเวลาเครื่อง ; ตัดจากสตริง ISO จะได้วันของ UTC ซึ่งช้าไปหนึ่งวันก่อน 7 โมงเช้า
function localMonthDay(iso: string) {
  const d = new Date(iso)
  return `${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`
}

const thisWeekCount = computed(() => {
  const weekAgo = Date.now() - 7 * 24 * 3600 * 1000
  return rows.value.filter((r) => new Date(r.date).getTime() >= weekAgo).length
})

function fmt(dateIso: string) {
  return new Date(dateIso).toLocaleDateString('th-TH', {
    day: 'numeric',
    month: 'short',
    year: 'numeric',
  })
}

function mins(sec: number) {
  return Math.round(sec / 60)
}
</script>

<template>
  <main class="page">
    <h2 class="week">สัปดาห์นี้ออกกำลังกาย {{ thisWeekCount }} ครั้ง</h2>

    <div class="card" v-if="painPoints.length >= 2">
      <h2>ระดับความปวดหลังออกกำลังกาย (0-10)</h2>
      <TrendChart :points="painPoints" :max="10" />
    </div>

    <template v-if="hasServer">
      <h2 class="section">อาการเจ็บที่แจ้งผู้ช่วย AI</h2>
      <p v-if="reportsFailed" class="card muted">ดึงข้อมูลจากเซิร์ฟเวอร์ไม่ได้ ลองใหม่ภายหลัง</p>
      <p v-else-if="reports === null" class="card muted">กำลังโหลด…</p>
      <p v-else-if="reports.length === 0" class="card muted">ยังไม่มีการแจ้งอาการเจ็บ</p>
      <ul v-else class="card history">
        <li v-for="r in reports" :key="r.id" class="row pain">
          <span class="meta">
            <span class="date">{{ fmtDateTime(r.reportedAt) }}</span>
            <span class="level">{{ r.level !== null ? `ระดับ ${r.level}/10` : 'ไม่ได้บอกระดับ' }}</span>
          </span>
          <span v-if="r.note" class="note">“{{ r.note }}”</span>
        </li>
      </ul>
    </template>

    <h2 class="section">ประวัติการออกกำลังกาย</h2>
    <p v-if="sorted.length === 0" class="card">ยังไม่มีบันทึก เริ่มออกกำลังกายครั้งแรกได้เลย</p>
    <ul v-else class="card history">
      <li v-for="r in sorted" :key="r.id" class="row">
        <span class="meta">
          <span class="date">{{ fmt(r.date) }}</span>
          <span>{{ r.durationSec !== null ? mins(r.durationSec) + ' นาที' : 'บันทึกอาการ' }}</span>
          <span v-if="r.painAfter !== undefined">ปวด {{ r.painAfter }}/10</span>
          <span v-else>—</span>
        </span>
        <span class="src"><AppIcon :name="r.source === 'device' ? 'wifi' : 'pencil'" /></span>
      </li>
    </ul>
  </main>
</template>

<style scoped>
.week {
  font-size: 1.4rem;
  margin-bottom: 1rem;
}

.section {
  margin: 1.25rem 0 0.25rem;
}

/* [TH] ประวัติเป็นรายการเดียว คั่นแต่ละแถวด้วยเส้น */
/* History is one list with a rule between rows. */
.history {
  list-style: none;
  padding-block: 0;
}

.row {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 0.75rem;
  padding: 0.75rem 0;
  font-variant-numeric: tabular-nums;
}

.meta {
  display: flex;
  flex-wrap: wrap;
  gap: 0 0.75rem;
}

.row + .row {
  border-top: 1px solid var(--c-border);
}

.date {
  font-weight: 600;
}

.src {
  font-size: 1.2rem;
  color: var(--c-muted);
}

/* A pain report reads as date and level on top, the patient's words below. */
.row.pain {
  flex-direction: column;
  align-items: flex-start;
  gap: 0.2rem;
}

.level {
  color: var(--c-accent);
  font-weight: 600;
}

.note,
.muted {
  color: var(--c-muted);
}
</style>
