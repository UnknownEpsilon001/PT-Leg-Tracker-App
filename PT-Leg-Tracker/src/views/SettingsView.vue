<script setup lang="ts">
// หน้าตั้งค่า: ตัวอักษรใหญ่ ที่อยู่เซิร์ฟเวอร์/รหัสอุปกรณ์ การเตือนประจำวัน ซิงก์ข้อมูล และส่งออก
// Settings screen: large font, server URL/device code, daily alarm, sync, and data export.
import { ref } from 'vue'
import { useRouter } from 'vue-router'
import AppIcon from '@/components/AppIcon.vue'
import { enableDailyAlarm, cancelDailyAlarm } from '@/lib/alarm'
import { buildExport, shareExport } from '@/lib/exporter'
import { syncNow } from '@/lib/api'
import { setTimings, type DeviceTimings } from '@/lib/device'
import { usePainLogStore } from '@/stores/painlog'
import { useProfileStore } from '@/stores/profile'
import { useQuizStore } from '@/stores/quiz'
import { useSessionsStore } from '@/stores/sessions'
import { useSettingsStore } from '@/stores/settings'

const router = useRouter()
const settings = useSettingsStore()
const profile = useProfileStore()
const sessions = useSessionsStore()
const quiz = useQuizStore()
const painLog = usePainLogStore()

const serverUrl = ref(settings.settings.serverUrl)
const deviceCode = ref(settings.settings.deviceCode)
const apiToken = ref(settings.settings.apiToken)
const alarmTime = ref(settings.settings.alarmTime)
const syncing = ref(false)
const syncMessage = ref('')
const exportMessage = ref('')
const alarmMessage = ref('')

// Cycle timing fields: kept as the text the user typed, not what the machine
// currently holds. A field left blank is never sent (it means "don't change it").
// [TH] ค่าเวลาของรอบ: เก็บเป็นข้อความตามที่ผู้ใช้พิมพ์ ไม่ใช่ค่าที่เครื่องถืออยู่ตอนนี้
//      ช่องไหนเว้นว่างไว้จะไม่ถูกส่งไป (แปลว่า "ไม่เปลี่ยนค่านั้น")
const timingLift = ref('')
const timingLower = ref('')
const timingHold = ref('')
const timingRest = ref('')
const timingMaxTravel = ref('')
const savingTimings = ref(false)
const timingsMessage = ref('')

async function toggleFont() {
  await settings.update({ fontLarge: !settings.settings.fontLarge })
}

async function saveServer() {
  await settings.update({
    serverUrl: serverUrl.value.trim(),
    deviceCode: deviceCode.value.trim(),
    apiToken: apiToken.value.trim(),
  })
  syncMessage.value = 'บันทึกแล้ว'
}

async function doSync() {
  syncing.value = true
  const ok = await syncNow()
  syncMessage.value = ok ? 'ดึงข้อมูลจากเครื่องสำเร็จ' : 'เชื่อมต่อไม่สำเร็จ ลองใหม่ภายหลัง'
  syncing.value = false
}

async function doExport() {
  try {
    const json = buildExport(profile.profile, sessions.sessions, quiz.results, painLog.painLogs)
    await shareExport(json, profile.profile?.patientCode ?? 'unknown')
  } catch {
    exportMessage.value = 'ส่งออกไม่สำเร็จ'
  }
}

async function toggleAlarm() {
  alarmMessage.value = ''
  try {
    if (settings.settings.alarmEnabled) {
      await cancelDailyAlarm()
      await settings.update({ alarmEnabled: false })
    } else {
      const ok = await enableDailyAlarm(alarmTime.value)
      if (!ok) {
        alarmMessage.value = 'ไม่ได้รับอนุญาตให้แจ้งเตือน เปิดได้ในตั้งค่าเครื่อง'
        return
      }
      await settings.update({ alarmEnabled: true, alarmTime: alarmTime.value })
    }
  } catch {
    alarmMessage.value = 'ตั้งการแจ้งเตือนไม่สำเร็จ'
  }
}

async function changeAlarmTime() {
  if (!settings.settings.alarmEnabled) return
  try {
    const ok = await enableDailyAlarm(alarmTime.value)
    if (ok) await settings.update({ alarmTime: alarmTime.value })
  } catch {
    alarmMessage.value = 'ตั้งการแจ้งเตือนไม่สำเร็จ'
  }
}

function fmtSync(iso: string | null) {
  return iso ? new Date(iso).toLocaleString('th-TH') : 'ยังไม่เคย'
}

// A blank field means "leave it alone" — parse only what the user actually
// typed, and clamp it to the documented bounds the same way stepTarget does,
// so an out-of-range value is corrected here rather than bounced by the
// server's 422 with a message that would wrongly suggest a network problem.
// [TH] ช่องว่างแปลว่า "ไม่ต้องเปลี่ยน" — แปลงเฉพาะค่าที่ผู้ใช้พิมพ์จริง ๆ แล้วบีบให้อยู่ในช่วงที่กำหนด
//      เหมือนกับ stepTarget เพื่อไม่ให้ค่าที่เกินช่วงถูกเซิร์ฟเวอร์ปฏิเสธด้วยข้อความที่บอกผิดว่าเป็นปัญหาการเชื่อมต่อ
function parsedSeconds(s: string, min: number, max: number): number | undefined {
  const trimmed = s.trim()
  if (trimmed === '') return undefined
  const n = Number(trimmed)
  if (!Number.isFinite(n)) return undefined
  // whole seconds: the server's fields are int and would 422 on 7.5
  // [TH] ปัดเป็นวินาทีเต็ม เพราะเซิร์ฟเวอร์รับเฉพาะจำนวนเต็ม ค่าอย่าง 7.5 จะถูกปฏิเสธ
  return Math.min(max, Math.max(min, Math.round(n)))
}

async function saveTimings() {
  timingsMessage.value = ''
  if (!settings.settings.serverUrl) {
    timingsMessage.value = 'ยังไม่ได้ตั้งค่าที่อยู่เซิร์ฟเวอร์'
    return
  }
  const timings: DeviceTimings = {}
  const lift = parsedSeconds(timingLift.value, 1, 20)
  const lower = parsedSeconds(timingLower.value, 1, 20)
  const hold = parsedSeconds(timingHold.value, 1, 60)
  const rest = parsedSeconds(timingRest.value, 1, 60)
  const maxTravel = parsedSeconds(timingMaxTravel.value, 1, 20)
  if (lift !== undefined) timings.liftSec = lift
  if (lower !== undefined) timings.lowerSec = lower
  if (hold !== undefined) timings.holdSec = hold
  if (rest !== undefined) timings.restSec = rest
  if (maxTravel !== undefined) timings.maxTravelSec = maxTravel
  if (Object.keys(timings).length === 0) return
  savingTimings.value = true
  try {
    await setTimings(settings.settings.serverUrl, settings.settings.deviceCode, timings)
    timingsMessage.value = 'บันทึกแล้ว'
  } catch {
    timingsMessage.value = 'บันทึกไม่สำเร็จ ลองใหม่ภายหลัง'
  } finally {
    savingTimings.value = false
  }
}
</script>

<template>
  <main class="page">
    <div class="card">
      <h2>การแสดงผล</h2>
      <button class="wide" @click="toggleFont">
        <AppIcon name="text-size" />
        {{ settings.settings.fontLarge ? 'ตัวหนังสือปกติ' : 'ตัวหนังสือใหญ่พิเศษ' }}
      </button>
    </div>

    <div class="card">
      <h2>การแจ้งเตือน</h2>
      <label>เวลาแจ้งเตือนออกกำลังกาย<input v-model="alarmTime" type="time" @change="changeAlarmTime" /></label>
      <button class="wide" :class="{ primary: !settings.settings.alarmEnabled }" @click="toggleAlarm">
        <AppIcon name="bell" />
        {{ settings.settings.alarmEnabled ? 'ปิดการแจ้งเตือน' : 'เปิดการแจ้งเตือน' }}
      </button>
      <p v-if="alarmMessage">{{ alarmMessage }}</p>
    </div>

    <div class="card">
      <h2>แบบทดสอบ (สำหรับเจ้าหน้าที่)</h2>
      <button class="wide" @click="router.push({ name: 'quiz', params: { quizId: 'post' } })">
        <AppIcon name="clipboard" /> แบบทดสอบหลังใช้งาน
      </button>
      <button class="wide" @click="router.push({ name: 'quiz', params: { quizId: 'satisfaction' } })">
        <AppIcon name="star" /> แบบประเมินความพึงพอใจ
      </button>
    </div>

    <div class="card">
      <h2>ส่งออกข้อมูล</h2>
      <button class="primary wide" @click="doExport"><AppIcon name="share" /> ส่งออกข้อมูล (JSON)</button>
      <p v-if="exportMessage">{{ exportMessage }}</p>
    </div>

    <div class="card">
      <h2>เซิร์ฟเวอร์ (สำหรับเจ้าหน้าที่)</h2>
      <label>ที่อยู่เซิร์ฟเวอร์<input v-model="serverUrl" type="url" placeholder="http://..." /></label>
      <label>รหัสเครื่อง (จากหน้าจอเครื่อง)<input v-model="deviceCode" type="text" placeholder="KNEE-01" /></label>
      <label>โทเคนเซิร์ฟเวอร์ (ถ้ามี)<input v-model="apiToken" type="password" autocomplete="off" placeholder="จากผู้ดูแลเซิร์ฟเวอร์" /></label>
      <button class="wide" @click="saveServer"><AppIcon name="save" /> บันทึก</button>
      <button class="wide" :disabled="syncing" @click="doSync">
        <AppIcon name="refresh" />
        {{ syncing ? 'กำลังดึงข้อมูล...' : 'ดึงข้อมูลจากเครื่องบริหาร' }}
      </button>
      <p>ดึงข้อมูลล่าสุด: {{ fmtSync(settings.settings.lastSync) }}</p>
      <p v-if="syncMessage">{{ syncMessage }}</p>
    </div>

    <div class="card">
      <h2>ตั้งค่าเครื่อง (สำหรับทดสอบ)</h2>
      <!--
        A change takes effect once the current session ends, and only if the
        machine comes online within 30 seconds. Sent to an offline machine, it
        expires and has to be saved again.
        [TH] การเปลี่ยนค่าจะมีผลเมื่อรอบปัจจุบันจบแล้ว และต้องให้เครื่องออนไลน์ภายใน 30 วินาที
             ถ้าเครื่องออฟไลน์อยู่ ค่าที่ส่งจะหมดอายุและต้องกดบันทึกใหม่
      -->
      <p class="hint-text">
        การเปลี่ยนค่าจะมีผลเมื่อรอบปัจจุบันจบแล้ว และต้องให้เครื่องออนไลน์ภายใน 30 วินาที
        ถ้าเครื่องออฟไลน์อยู่ ค่าที่ส่งจะหมดอายุและต้องกดบันทึกใหม่
      </p>
      <label>ยกขึ้น (วินาที)<input v-model="timingLift" type="number" min="1" max="20" placeholder="ไม่เปลี่ยน" /></label>
      <label>ลดลง (วินาที)<input v-model="timingLower" type="number" min="1" max="20" placeholder="ไม่เปลี่ยน" /></label>
      <label>ค้าง (วินาที)<input v-model="timingHold" type="number" min="1" max="60" placeholder="ไม่เปลี่ยน" /></label>
      <label>พัก (วินาที)<input v-model="timingRest" type="number" min="1" max="60" placeholder="ไม่เปลี่ยน" /></label>
      <label>
        เวลาเดินทางสูงสุด (วินาที)
        <input v-model="timingMaxTravel" type="number" min="1" max="20" placeholder="ไม่เปลี่ยน" />
      </label>
      <button class="wide" :disabled="savingTimings" @click="saveTimings">
        <AppIcon name="save" />
        {{ savingTimings ? 'กำลังบันทึก...' : 'บันทึกค่าเครื่อง' }}
      </button>
      <p v-if="timingsMessage">{{ timingsMessage }}</p>
    </div>

    <div class="card">
      <h2>ข้อมูลผู้ใช้</h2>
      <p>{{ profile.profile?.name }} (รหัส {{ profile.profile?.patientCode }})</p>
      <button class="wide" @click="router.push({ name: 'setup' })">
        <AppIcon name="pencil" /> แก้ไขข้อมูล
      </button>
    </div>

    <p class="credit">By Leo ;3</p>
  </main>
</template>

<style scoped>
.wide {
  width: 100%;
  margin-bottom: 0.5rem;
}

label {
  display: block;
  margin-bottom: 0.75rem;
  font-weight: 600;
}

.hint-text {
  font-weight: 400;
  color: var(--c-muted);
  margin-bottom: 0.75rem;
}

.credit {
  text-align: center;
  color: var(--c-muted);
}
</style>
