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
import { getServerVersion, requestServerUpdate, type ServerVersion } from '@/lib/update'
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

const adminKey = ref(settings.settings.adminKey)
const serverInfo = ref<ServerVersion | null>(null)
const checkingServer = ref(false)
const updatingServer = ref(false)
const updateMessage = ref('')

// The key is saved on first use, so staff type it once per phone.
// [TH] บันทึกกุญแจเมื่อใช้ครั้งแรก เจ้าหน้าที่จึงพิมพ์แค่ครั้งเดียวต่อเครื่อง
async function checkServer() {
  updateMessage.value = ''
  checkingServer.value = true
  try {
    await settings.update({ adminKey: adminKey.value.trim() })
    serverInfo.value = await getServerVersion(settings.settings.serverUrl, adminKey.value)
  } catch (err) {
    updateMessage.value = (err as Error).message
  } finally {
    checkingServer.value = false
  }
}

async function updateServer() {
  updateMessage.value = ''
  updatingServer.value = true
  try {
    await settings.update({ adminKey: adminKey.value.trim() })
    await requestServerUpdate(settings.settings.serverUrl, adminKey.value)
    updateMessage.value = 'ส่งคำขอแล้ว เซิร์ฟเวอร์จะอัปเดตและเปิดใหม่ภายในไม่กี่นาที'
  } catch (err) {
    updateMessage.value = (err as Error).message
  } finally {
    updatingServer.value = false
  }
}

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
    <!-- [TH] ส่วนของผู้ป่วย มีแค่ 3 แถว ที่เหลืออยู่ในส่วนเจ้าหน้าที่ด้านล่าง -->
    <!-- Patient rows: only three; everything else sits in the staff section below. -->
    <div class="row">
      <AppIcon name="text-size" />
      <span class="row-text">ตัวหนังสือใหญ่พิเศษ</span>
      <button
        class="switch"
        role="switch"
        :aria-checked="settings.settings.fontLarge"
        aria-label="ตัวหนังสือใหญ่พิเศษ"
        @click="toggleFont"
      >
        <span></span>
      </button>
    </div>

    <div class="row">
      <AppIcon name="bell" />
      <span class="row-text">
        แจ้งเตือนรายวัน
        <input
          v-model="alarmTime"
          type="time"
          class="time"
          aria-label="เวลาแจ้งเตือนออกกำลังกาย"
          @change="changeAlarmTime"
        />
      </span>
      <button
        class="switch"
        role="switch"
        :aria-checked="settings.settings.alarmEnabled"
        aria-label="แจ้งเตือนรายวัน"
        @click="toggleAlarm"
      >
        <span></span>
      </button>
    </div>
    <p v-if="alarmMessage" class="error">{{ alarmMessage }}</p>

    <button class="row profile" @click="router.push({ name: 'setup' })">
      <AppIcon name="pencil" />
      <span class="row-text">
        คุณ{{ profile.profile?.name }}
        <small>รหัสผู้ป่วย {{ profile.profile?.patientCode }}</small>
      </span>
    </button>

    <button class="row about-row" @click="router.push({ name: 'about' })">
      <span class="row-text">คณะผู้จัดทำ</span>
    </button>

    <details class="staff">
      <summary>สำหรับเจ้าหน้าที่</summary>

      <div class="card">
        <h2>แบบทดสอบ (สำหรับเจ้าหน้าที่)</h2>
        <button class="wide" @click="router.push({ name: 'quiz', params: { quizId: 'post' } })">
          <AppIcon name="clipboard" /> แบบทดสอบหลังใช้งาน
        </button>
        <button
          class="wide"
          @click="router.push({ name: 'quiz', params: { quizId: 'satisfaction' } })"
        >
          <AppIcon name="star" /> แบบประเมินความพึงพอใจ
        </button>
      </div>

      <div class="card">
        <h2>ส่งออกข้อมูล</h2>
        <button class="primary wide" @click="doExport">
          <AppIcon name="share" /> ส่งออกข้อมูล (JSON)
        </button>
        <p v-if="exportMessage">{{ exportMessage }}</p>
      </div>

      <div class="card">
        <h2>เซิร์ฟเวอร์ (สำหรับเจ้าหน้าที่)</h2>
        <label
          >ที่อยู่เซิร์ฟเวอร์<input v-model="serverUrl" type="url" placeholder="http://..."
        /></label>
        <label
          >รหัสเครื่อง (จากหน้าจอเครื่อง)<input
            v-model="deviceCode"
            type="text"
            placeholder="KNEE-01"
        /></label>
        <label
          >โทเคนเซิร์ฟเวอร์ (ถ้ามี)<input
            v-model="apiToken"
            type="password"
            autocomplete="off"
            placeholder="จากผู้ดูแลเซิร์ฟเวอร์"
        /></label>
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
        <label
          >ยกขึ้น (วินาที)<input
            v-model="timingLift"
            type="number"
            min="1"
            max="20"
            placeholder="ไม่เปลี่ยน"
        /></label>
        <label
          >ลดลง (วินาที)<input
            v-model="timingLower"
            type="number"
            min="1"
            max="20"
            placeholder="ไม่เปลี่ยน"
        /></label>
        <label
          >ค้าง (วินาที)<input
            v-model="timingHold"
            type="number"
            min="1"
            max="60"
            placeholder="ไม่เปลี่ยน"
        /></label>
        <label
          >พัก (วินาที)<input
            v-model="timingRest"
            type="number"
            min="1"
            max="60"
            placeholder="ไม่เปลี่ยน"
        /></label>
        <label>
          เวลาเดินทางสูงสุด (วินาที)
          <input
            v-model="timingMaxTravel"
            type="number"
            min="1"
            max="20"
            placeholder="ไม่เปลี่ยน"
          />
        </label>
        <button class="wide" :disabled="savingTimings" @click="saveTimings">
          <AppIcon name="save" />
          {{ savingTimings ? 'กำลังบันทึก...' : 'บันทึกค่าเครื่อง' }}
        </button>
        <p v-if="timingsMessage">{{ timingsMessage }}</p>
      </div>

      <div class="card">
        <h2>อัปเดตเซิร์ฟเวอร์</h2>
        <label
          >กุญแจแอดมิน<input
            v-model="adminKey"
            type="password"
            autocomplete="off"
            placeholder="ADMIN_TOKEN จาก server/.env"
        /></label>
        <button class="wide" :disabled="checkingServer || !adminKey" @click="checkServer">
          <AppIcon name="refresh" />
          {{ checkingServer ? 'กำลังตรวจ (อาจนานถึง 1 นาที)...' : 'ตรวจเวอร์ชันเซิร์ฟเวอร์' }}
        </button>
        <p v-if="serverInfo">
          รุ่นที่รันอยู่ {{ serverInfo.running.version }} ({{ serverInfo.running.commit }})<br />
          รีลีสล่าสุด {{ serverInfo.latestRelease ?? 'ยังไม่มี' }}
          <template v-if="serverInfo.pending"><br />มีคำขออัปเดตรออยู่</template>
          <template v-if="serverInfo.lastFailed"
            ><br />อัปเดตครั้งก่อนล้มเหลว ({{ serverInfo.lastFailed.ref }})</template
          >
        </p>
        <button class="wide" :disabled="updatingServer || !adminKey" @click="updateServer">
          <AppIcon name="save" />
          {{ updatingServer ? 'กำลังส่งคำขอ...' : 'อัปเดตเซิร์ฟเวอร์เป็น main ล่าสุด' }}
        </button>
        <p v-if="updateMessage">{{ updateMessage }}</p>
      </div>
    </details>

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
  margin-top: 1.5rem;
}

.row {
  display: flex;
  align-items: center;
  gap: 0.75rem;
  width: 100%;
  min-height: 4rem;
  padding: 0.5rem 0;
  border: 0;
  border-bottom: 1px solid var(--c-border);
  border-radius: 0;
  background: transparent;
  color: var(--c-text);
  font-weight: 500;
  text-align: left;
}

.row > :deep(.app-icon) {
  color: var(--c-primary-dark);
  font-size: 1.2rem;
}

.row-text {
  flex: 1;
  display: flex;
  flex-direction: column;
}

.row-text small {
  color: var(--c-muted);
  font-weight: 400;
  font-size: 0.85rem;
}

.time {
  width: auto;
  min-height: 2.5rem;
  margin-top: 0.25rem;
  padding: 0.25rem 0.5rem;
}

/* [TH] สวิตช์เปิด/ปิด ขนาดใหญ่ให้กดง่าย */
/* A large on/off switch. */
.switch {
  flex-shrink: 0;
  width: 3.4rem;
  min-height: 2rem;
  height: 2rem;
  padding: 0.2rem;
  border: 0;
  border-radius: 1rem;
  background: var(--c-border);
  justify-content: flex-start;
}

.switch span {
  width: 1.6rem;
  height: 1.6rem;
  border-radius: 50%;
  background: #fff;
}

.switch[aria-checked='true'] {
  background: var(--c-primary);
  justify-content: flex-end;
}

/* [TH] ส่วนเจ้าหน้าที่ซ่อนไว้ กดเพื่อเปิด ผู้ป่วยจะได้ไม่เผลอเปลี่ยนค่า */
/* Staff settings stay folded so a patient does not change them by accident. */
.staff {
  margin-top: 1.5rem;
  border-radius: 0.875rem;
  background: var(--c-primary-wash);
  padding: 0 1rem;
}

.staff summary {
  min-height: 3.5rem;
  display: flex;
  align-items: center;
  font-weight: 600;
  cursor: pointer;
}

.staff summary::after {
  content: '+';
  margin-left: auto;
  font-size: 1.4rem;
  color: var(--c-primary-dark);
}

.staff[open] summary::after {
  content: '−';
}

.staff[open] {
  padding-bottom: 1rem;
}

.staff .card {
  border-top-color: var(--c-border);
}
</style>
