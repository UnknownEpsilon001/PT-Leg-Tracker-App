<script setup lang="ts">
// หน้าบันทึกของฉัน: วันที่ทำแล้วในสัปดาห์นี้ กราฟความปวด อาการที่แจ้งผู้ช่วย AI และประวัติการออกกำลังกาย
// Records screen: days done this week, pain trend chart, pain told to the AI, and exercise history.
import { computed, onMounted, ref } from 'vue'
import AppIcon from '@/components/AppIcon.vue'
import TrendChart from '@/components/TrendChart.vue'
import { getPainReports } from '@/lib/device'
import { buildRecordRows, dayLabel, weekDone } from '@/lib/records'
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

const DAY_NAMES = ['จ', 'อ', 'พ', 'พฤ', 'ศ', 'ส', 'อา']
const week = computed(() => weekDone(rows.value))
const daysDone = computed(() => week.value.filter(Boolean).length)

// The chart in words: compare the oldest and newest point shown.
// [TH] บอกแนวโน้มเป็นคำ: เทียบจุดแรกกับจุดล่าสุดในกราฟ
const trend = computed(() => {
  const p = painPoints.value
  if (p.length < 2) return ''
  const diff = p[p.length - 1]!.value - p[0]!.value
  return diff < 0 ? 'ปวดลดลง' : diff > 0 ? 'ปวดเพิ่มขึ้น' : 'ปวดเท่าเดิม'
})

function mins(sec: number) {
  return Math.round(sec / 60)
}
</script>

<template>
  <main class="page">
    <section class="week">
      <h2>สัปดาห์นี้ทำแล้ว {{ daysDone }} วัน</h2>
      <ol class="days">
        <li v-for="(d, i) in DAY_NAMES" :key="d" :class="{ on: week[i] }">
          <span class="dot"><AppIcon v-if="week[i]" name="check" /></span>
          {{ d }}
        </li>
      </ol>
    </section>

    <section v-if="painPoints.length >= 2" class="chart">
      <h2>ความปวดหลังออกกำลังกาย</h2>
      <TrendChart :points="painPoints" :max="10" />
      <p class="trend">{{ trend }}</p>
    </section>

    <template v-if="hasServer">
      <h2 class="section">อาการเจ็บที่แจ้งผู้ช่วย AI</h2>
      <p v-if="reportsFailed" class="empty">ดึงข้อมูลจากเซิร์ฟเวอร์ไม่ได้ ลองใหม่ภายหลัง</p>
      <p v-else-if="reports === null" class="empty">กำลังโหลด…</p>
      <p v-else-if="reports.length === 0" class="empty">ยังไม่มีการแจ้งอาการเจ็บ</p>
      <ul v-else class="history">
        <li v-for="r in reports" :key="r.id" class="row pain">
          <span class="meta">
            <span class="date">{{ fmtDateTime(r.reportedAt) }}</span>
            <span class="level">{{
              r.level !== null ? `ระดับ ${r.level}/10` : 'ไม่ได้บอกระดับ'
            }}</span>
          </span>
          <span v-if="r.note" class="note">“{{ r.note }}”</span>
        </li>
      </ul>
    </template>

    <h2 class="section">ประวัติ</h2>
    <p v-if="sorted.length === 0" class="empty">ยังไม่มีบันทึก เริ่มออกกำลังกายครั้งแรกได้เลย</p>
    <ul v-else class="history">
      <li v-for="r in sorted" :key="r.id" class="row">
        <span class="meta">
          <span class="date">{{ dayLabel(r.date) }}</span>
          <span class="sub">
            {{ r.durationSec !== null ? mins(r.durationSec) + ' นาที' : 'บันทึกอาการ' }}
            <template v-if="r.painAfter !== undefined">&nbsp; ปวด {{ r.painAfter }}/10</template>
          </span>
        </span>
        <span class="src"><AppIcon :name="r.source === 'device' ? 'wifi' : 'pencil'" /></span>
      </li>
    </ul>
  </main>
</template>

<style scoped>
.week {
  padding: 1rem;
  border-radius: 1rem;
  background: var(--c-primary-wash);
  margin-bottom: 1.25rem;
}

.week h2 {
  color: var(--c-primary-dark);
  margin-bottom: 0.6rem;
}

.days {
  display: flex;
  justify-content: space-between;
  list-style: none;
  padding: 0;
}

.days li {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 0.2rem;
  font-size: 0.8rem;
  color: var(--c-muted);
}

.dot {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 1.9rem;
  height: 1.9rem;
  border-radius: 50%;
  background: var(--c-card);
  color: #fff;
  font-size: 0.9rem;
}

.days li.on .dot {
  background: var(--c-primary);
}

.chart h2 {
  margin-bottom: 0.25rem;
}

.trend {
  text-align: right;
  font-weight: 600;
  color: var(--c-primary);
}

.section {
  margin: 1.25rem 0 0.25rem;
}

.empty {
  color: var(--c-muted);
}

/* [TH] ประวัติเป็นรายการเดียว คั่นแต่ละแถวด้วยเส้น */
/* History is one list with a rule between rows. */
.history {
  list-style: none;
  padding: 0;
}

.row {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 0.75rem;
  padding: 0.7rem 0;
  font-variant-numeric: tabular-nums;
}

.row + .row {
  border-top: 1px solid var(--c-border);
}

.meta {
  display: flex;
  flex-direction: column;
}

.date {
  font-weight: 600;
}

.sub {
  color: var(--c-muted);
  font-size: 0.9rem;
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

.note {
  color: var(--c-muted);
}
</style>
