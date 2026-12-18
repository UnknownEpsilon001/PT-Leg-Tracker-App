<script setup lang="ts">
// หน้าออกกำลังกาย: สั่งเริ่ม/หยุดเครื่องผ่านเซิร์ฟเวอร์ แสดงเวลา/จำนวนรอบสด บันทึกความปวดก่อน-หลัง
// Exercise screen: start/stop the device via the server, live timer/reps, before/after pain logging.
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import AppIcon from '@/components/AppIcon.vue'
import PainScale from '@/components/PainScale.vue'
import ConfettiBurst from '@/components/ConfettiBurst.vue'
import StepBar from '@/components/StepBar.vue'
import TargetStepper from '@/components/TargetStepper.vue'
import { flushClaims, queueClaim } from '@/lib/claims'
import { loadDeviceGuide } from '@/lib/content'
import { DeviceError, getCurrent, queueStart, queueStop, setTarget } from '@/lib/device'
import { canOpenConfirm, confirmSeed, planConfirmStep } from '@/lib/start-confirm'
import { performTargetStep, planTargetStep } from '@/lib/target-step'
import { usePainLogStore } from '@/stores/painlog'
import { useProfileStore } from '@/stores/profile'
import { useSettingsStore } from '@/stores/settings'

const router = useRouter()
const painLogStore = usePainLogStore()
const profileStore = useProfileStore()
const settings = useSettingsStore()

const phase = ref<'before' | 'starting' | 'running' | 'after'>('before')
const painBefore = ref<number | null>(null)
const painAfter = ref<number | null>(null)
const shareScores = ref(false)
const sessionId = ref<string | null>(null)
const elapsedSec = ref<number | null>(null)
const reps = ref(0)
// null = we have not yet learned the machine's real target. Never guess a
// number here — an explicit 0 sent to the device means "run until STOP",
// so an unlearned target must send no body at all (see start()) rather
// than silently commanding an unlimited session.
// [TH] null = ยังไม่รู้ค่าเป้าหมายจริงของเครื่อง ห้ามเดาเป็นตัวเลข เพราะถ้าส่ง 0 ไปตรงๆ
//      จะแปลว่า "ทำไปเรื่อยๆ ไม่จำกัด" ดังนั้นถ้ายังไม่รู้ค่า ตอนเริ่ม (start()) จะไม่ส่งค่านี้ไปเลย
//      แทนที่จะสั่งแบบไม่จำกัดโดยที่ผู้ใช้ไม่ได้ตั้งใจ
const target = ref<number | null>(null)
// Distinguishes *why* target is null: "never learned a value" (false) vs "an
// edit just succeeded on the server but the read that would confirm the new
// number failed" (true). The second case still renders as unknown — the app
// declines to assert a number it cannot vouch for, so start() sends no body
// and the edit that already took effect server-side survives — but the
// wording tells the user their tap worked rather than looking like it broke.
// [TH] แยกว่า "ทำไม" ค่าเป้าหมายถึงเป็น null: "ยังไม่เคยรู้ค่าเลย" (false) กับ "เพิ่งแก้ค่าสำเร็จ
//      ที่เซิร์ฟเวอร์ แต่การอ่านยืนยันค่าใหม่ล้มเหลว" (true) กรณีหลังก็ยังแสดงเป็น "ไม่ทราบ" เหมือนกัน
//      แอปจะไม่ยืนยันตัวเลขที่พิสูจน์ไม่ได้ ตอนกดเริ่มจะไม่ส่งค่านี้ไป การแก้ไขที่สำเร็จแล้วที่เซิร์ฟเวอร์
//      จะได้ไม่ถูกทับ แต่ข้อความจะบอกผู้ใช้ว่าที่กดไปนั้นสำเร็จ ไม่ใช่ว่าพัง
const targetUnconfirmed = ref(false)
// The value the latest tap asked for, while its request is still in flight. Taps
// accumulate on this rather than on `target`, which only ever holds a number the
// server confirmed. Without it each tap computed its next value from the last
// CONFIRMED number, so three quick taps on 10 all computed 11 and the user got
// +1 for three presses with nothing to show the other two were dropped.
// [TH] ค่าที่การกดครั้งล่าสุดขอไว้ ระหว่างที่คำขอยังไม่ได้คำตอบ
//      การกดจะสะสมบนค่านี้ ไม่ใช่บน target ซึ่งเก็บเฉพาะตัวเลขที่เซิร์ฟเวอร์ยืนยันแล้ว
//      ถ้าไม่มีค่านี้ การกดแต่ละครั้งจะคำนวณค่าถัดไปจากตัวเลขที่ยืนยันล่าสุด
//      การกดเร็วๆ สามครั้งบนค่า 10 จึงคำนวณได้ 11 ทั้งสามครั้ง ผู้ใช้กดสามทีแต่ได้เพิ่มแค่หนึ่ง
//      โดยไม่มีอะไรบอกว่าอีกสองครั้งหายไป
const targetPending = ref<number | null>(null)
// What the stepper reads and writes: the pending value while one is outstanding,
// the confirmed one otherwise.
// [TH] ค่าที่ปุ่มปรับใช้อ่านและเขียน คือค่าที่ค้างอยู่ถ้ามี ถ้าไม่มีก็ใช้ค่าที่ยืนยันแล้ว
const targetShown = computed(() => targetPending.value ?? target.value)
const targetLabel = computed(() => {
  if (targetShown.value === null)
    return targetUnconfirmed.value ? 'ส่งค่าไปแล้ว แต่ยืนยันค่าจริงไม่ได้' : 'ไม่ทราบค่า'
  return targetShown.value > 0 ? `${targetShown.value} รอบ` : 'ไม่จำกัด'
})
const attachAvailable = ref(false)
const connLost = ref(false)
const otherRun = ref(false)
const errorMsg = ref('')

// Before the machine starts the screen walks through three steps: pain before,
// reps for this session, then wear the device and start.
// [TH] ก่อนเครื่องเริ่ม หน้าจอมี 3 ขั้น: ความปวดก่อนเริ่ม จำนวนรอบของครั้งนี้ แล้วสวมอุปกรณ์และกดเริ่ม
const step = ref<1 | 2 | 3>(1)

// The rep count chosen in step 2. This value only ever reaches queueStart — it
// is never written through setTarget — so a one-off choice here never becomes
// the machine's stored default. 0 is a legal choice ("run until STOP"), so
// confirmValue is a plain number, never null. repsKnown stays false until the
// machine's real target has been learned; until then step 2 offers no stepper
// and start sends no number at all.
// [TH] จำนวนรอบที่เลือกในขั้นที่ 2 ค่านี้ไปถึงแค่ queueStart เท่านั้น ไม่เคยเขียนผ่าน setTarget
//      ทางเลือกครั้งเดียวตรงนี้จึงไม่กลายเป็นค่าเริ่มต้นที่เครื่องจำไว้ 0 เป็นค่าที่เลือกได้จริง ("ทำไปเรื่อยๆ")
//      repsKnown เป็น false จนกว่าจะรู้ค่าเป้าหมายจริงของเครื่อง ระหว่างนั้นขั้นที่ 2 ไม่มีปุ่มปรับ และตอนเริ่มจะไม่ส่งตัวเลขไป
const confirmValue = ref(0)
const repsKnown = ref(false)
const confirmLabel = computed(() => (confirmValue.value > 0 ? `${confirmValue.value}` : 'ไม่จำกัด'))
const wearImage = ref<string | null>(null)

let poller: ReturnType<typeof setTimeout> | null = null
let disposed = false
// Bumped by stopPolling so a poll still in flight when polling stops (stop(),
// failOffline) cannot land afterwards and flip the phase back to 'running'.
// [TH] เพิ่มค่าทุกครั้งที่ stopPolling ผลของการอ่านสถานะที่ค้างอยู่ตอนหยุดจะได้ไม่ย้อนกลับมาเปลี่ยนหน้าจอ
let pollGen = 0
const startRequestPending = ref(false)
const saving = ref(false)
// A STOP was sent but the device has not confirmed it yet.
// [TH] ส่งคำสั่งหยุดแล้วแต่เครื่องยังไม่ยืนยัน
const stopPending = ref(false)
let stopFailed = false
// Bumped when the user cancels while queueStart is still in flight.
// [TH] เพิ่มค่าเมื่อผู้ใช้ยกเลิกระหว่างที่คำขอเริ่มยังค้างอยู่
let cancelGen = 0

const serverUrl = computed(() => settings.settings.serverUrl.trim())
const deviceCode = computed(() => settings.settings.deviceCode.trim())
const canShare = computed(() => sessionId.value && deviceCode.value && profileStore.profile?.patientCode &&
  serverUrl.value.startsWith('https://') && settings.settings.apiToken?.trim())

const clock = computed(() => {
  if (elapsedSec.value === null) return '--:--'
  const m = String(Math.floor(elapsedSec.value / 60)).padStart(2, '0')
  const s = String(elapsedSec.value % 60).padStart(2, '0')
  return `${m}:${s}`
})

// How full the running ring is: reps against the target, or a full ring when
// the session has no limit (or the target is unknown).
// [TH] วงแหวนเต็มแค่ไหน: จำนวนรอบเทียบกับเป้าหมาย ถ้าไม่จำกัดหรือไม่ทราบค่า วงจะเต็มวง
const ringPct = computed(() => {
  const t = targetShown.value
  return t !== null && t > 0 ? Math.min(100, (reps.value / t) * 100) : 100
})

// What the after screen says was done. "ทำครบ" only when the target was reached.
// [TH] ข้อความสรุปหลังจบ ใช้คำว่า "ทำครบ" เฉพาะเมื่อถึงเป้าหมายจริง
const doneTitle = computed(() => {
  const t = targetShown.value
  return t !== null && t > 0 && reps.value >= t
    ? `ทำครบ ${reps.value} รอบแล้ว`
    : `ทำได้ ${reps.value} รอบ`
})
const doneTime = computed(() => {
  const s = elapsedSec.value
  if (!s) return ''
  const m = Math.floor(s / 60)
  return m > 0 ? `ใช้เวลา ${m} นาที ${s % 60} วินาที` : `ใช้เวลา ${s} วินาที`
})

function stopPolling() {
  pollGen++
  if (poller) clearTimeout(poller)
  poller = null
}

function startPolling() {
  stopPolling()
  const gen = pollGen
  // Run one request at a time. setInterval allowed a slow older response to
  // land after a newer one and made the clock jump backwards (23, 21, 22...).
  // The device/server value is authoritative; the app does not run a second
  // competing session clock between responses.
  // [TH] อ่านทีละคำขอเท่านั้น เดิม setInterval ทำให้คำตอบเก่าที่ช้ากว่ามาถึงหลังคำตอบใหม่
  //      จนเวลาเด้งถอยหลัง แอปจึงใช้เวลาจากเครื่อง/เซิร์ฟเวอร์โดยตรง ไม่จับเวลาแข่งเอง
  void poll(gen)
}

async function poll(gen = pollGen) {
  try {
    const cur = await getCurrent(serverUrl.value, deviceCode.value)
    if (disposed || gen !== pollGen) return
    connLost.value = !cur.deviceOnline
    if (cur.stopPending) {
      stopPending.value = true
      if (cur.state !== 'running') {
        errorMsg.value = 'กำลังรอเครื่องยืนยันการหยุด'
        return
      }
    }
    // Keep STOP reachable without assigning another run's counters to this patient.
    if (phase.value === 'running' && cur.state !== 'idle') {
      otherRun.value = cur.state === 'starting' ||
        (sessionId.value !== null && sessionId.value !== cur.sessionId)
      if (otherRun.value) {
        errorMsg.value = 'พบรอบใหม่ ตัวเลขที่แสดงเป็นของรอบเดิม ปุ่มหยุดจะสั่งหยุดเครื่องรอบปัจจุบัน'
        return
      }
    }
    // The target is the machine's, not ours — every successful poll re-reads it.
    // [TH] เป้าหมายเป็นของเครื่อง ไม่ใช่ของแอป การอ่านสถานะทุกครั้งที่สำเร็จจะอัปเดตค่าตามจริงเสมอ
    target.value = cur.targetReps
    targetUnconfirmed.value = false
    if (cur.state === 'running') {
      phase.value = 'running'
      if (!cur.deviceOnline) {
        errorMsg.value = 'เครื่องออฟไลน์ ตัวเลขเป็นข้อมูลล่าสุดที่ได้รับ กรุณาตรวจสอบที่เครื่อง'
      } else {
        errorMsg.value = stopFailed ? 'ยังยืนยันการหยุดเครื่องไม่ได้ กดหยุดอีกครั้ง' : ''
      }
      // Within one session the clock and the reps only move forward. A reply that
      // carries a slightly older value (a late heartbeat) keeps what is shown.
      // [TH] ในรอบเดียวกัน เวลาและจำนวนครั้งเดินหน้าเท่านั้น ค่าที่เก่ากว่าเล็กน้อยจะไม่ทับค่าที่แสดงอยู่
      const shownSec = elapsedSec.value
      const back =
        shownSec !== null && cur.elapsedSec < shownSec && shownSec - cur.elapsedSec <= 3
      elapsedSec.value = back ? shownSec : cur.elapsedSec
      reps.value = cur.reps < reps.value ? reps.value : cur.reps
      // L3: the pain check-in belongs to the run this screen started or joined. A
      // different id later (A -> B) is a new run; it must not take over A's entry.
      // [TH] การบันทึกความปวดผูกกับรอบที่หน้านี้เริ่มหรือเข้าร่วม ถ้ามีรหัสอื่นโผล่มาทีหลังจะไม่ทับรอบเดิม
      if (sessionId.value === null) sessionId.value = cur.sessionId
    } else if (cur.state === 'starting') {
      if (!cur.deviceOnline) {
        connLost.value = true
        errorMsg.value = 'เครื่องออฟไลน์ แต่คำสั่งเริ่มยังค้างอยู่ กดยกเลิกได้'
      }
    } else if (phase.value === 'starting' && stopPending.value) {
      if (!cur.deviceOnline) {
        errorMsg.value = 'ยังยืนยันการหยุดเครื่องไม่ได้'
        return
      }
      stopPolling()
      stopPending.value = false
      errorMsg.value = ''
      phase.value = 'before'
    } else if (phase.value === 'starting') {
      // command expired before the device ever confirmed → device offline
      failOffline()
    } else if (cur.deviceOnline === false) {
      // L1: the server says idle only because the device went silent. That is not
      // proof the leg stopped, so keep the session open and say so.
      // [TH] เซิร์ฟเวอร์ว่างเพราะเครื่องเงียบ ไม่ใช่หลักฐานว่าเครื่องหยุดจริง จึงคงหน้าไว้และแจ้งผู้ใช้
      connLost.value = true
      errorMsg.value = 'ยังยืนยันการหยุดเครื่องไม่ได้'
    } else {
      // device finished (by itself or via our stop)
      stopPending.value = false
      errorMsg.value = ''
      stopPolling()
      phase.value = 'after'
    }
  } catch {
    if (disposed || gen !== pollGen) return
    connLost.value = true // keep last-known values; keep polling
    if (phase.value === 'starting') {
      errorMsg.value = 'ยังยืนยันสถานะเครื่องไม่ได้ กดยกเลิกได้หรือตรวจสอบที่เครื่อง'
    }
  } finally {
    if (!disposed && gen === pollGen && (phase.value === 'starting' || phase.value === 'running')) {
      poller = setTimeout(() => void poll(gen), 1000)
    }
  }
}

function failOffline() {
  stopPolling()
  phase.value = 'before'
  errorMsg.value = 'เครื่องออฟไลน์'
}

// Withdraws a start the machine has not begun. The server drops the queued start,
// or sends stop if the machine already picked it up, so the leg cannot lift later.
// [TH] ยกเลิกคำสั่งเริ่มที่เครื่องยังไม่ได้ทำ เซิร์ฟเวอร์ลบคำสั่งที่ค้าง หรือสั่งหยุดถ้าเครื่องรับไปแล้ว
async function cancelStart() {
  stopPolling()
  const gen = ++cancelGen
  try {
    const stoppedId = await queueStop(serverUrl.value, deviceCode.value)
    if (disposed || gen !== cancelGen) return
    // A missing session ID can also mean START was fetched but not acknowledged.
    stopPending.value = true
    stopFailed = false
    errorMsg.value = 'กำลังรอเครื่องยืนยันการหยุด'
    if (stoppedId) {
      sessionId.value ??= stoppedId
      phase.value = 'running'
    } else {
      phase.value = 'starting'
    }
    startPolling()
    return
  } catch (err) {
    if (disposed || gen !== cancelGen) return
    if (!(err instanceof DeviceError && err.kind === 'idle')) {
      if (phase.value === 'before') phase.value = 'starting'
      errorMsg.value = 'ยังยืนยันการยกเลิกไม่ได้ กดยกเลิกอีกครั้งหรือตรวจสอบที่เครื่อง'
      startPolling()
      return
    }
  }
  if (disposed || gen !== cancelGen) return
  stopPending.value = false
  errorMsg.value = ''
  phase.value = 'before'
}

// The controller owns the target: this sends the change, then re-reads /current
// once to bring the real value back, so the phone stays in sync with the
// machine even when the target was changed on the machine's own screen. The
// re-read (not a local echo of `next`) is what lets this run before a session
// has started, when no poll loop exists yet to pick the change up on its own —
// without it, a successful edit here would sit unseen until start() sent the
// stale pre-edit number back to the device, silently undoing the user's tap.
// [TH] ค่าเป้าหมายเป็นของเครื่อง ตรงนี้ส่งคำขอเปลี่ยนแล้วอ่านสถานะ /current ซ้ำอีกครั้งเพื่อดึงค่าจริงกลับมา
//      หน้าจอจะได้ตรงกับเครื่องเสมอ รวมถึงตอนที่มีคนเปลี่ยนค่าที่หน้าจอ CYD การอ่านซ้ำ (ไม่ใช่การจำค่า next ไว้เอง)
//      คือสิ่งที่ทำให้ใช้งานได้ก่อนเริ่มเซสชัน ตอนที่ยังไม่มีลูปอ่านสถานะทำงานอยู่ ถ้าไม่อ่านซ้ำ การกดที่สำเร็จ
//      จะไม่ถูกแสดงเลย จนกว่า start() จะส่งค่าเก่าก่อนแก้ไขกลับไปทับโดยที่ผู้ใช้ไม่รู้ตัว
let targetOpSeq = 0 // guards against a slower earlier tap's re-read landing after a later tap's
async function stepTarget(delta: number) {
  // The decision branching (setTarget success/fail × re-read success/fail × a stale tap)
  // lives in src/lib/target-step.ts, where it is covered by tests that do not need to mount
  // this component. This function only owns the refs: it plans the step, shows the pending
  // value immediately, and applies whatever outcome the module reports.
  // [TH] เงื่อนไขการตัดสินใจ (setTarget สำเร็จ/ล้มเหลว × อ่านยืนยันสำเร็จ/ล้มเหลว × การกดที่ค้างเก่า)
  //      อยู่ใน src/lib/target-step.ts ซึ่งมีชุดทดสอบครอบคลุมโดยไม่ต้อง mount คอมโพเนนต์นี้
  //      ฟังก์ชันนี้ดูแลแค่ ref: วางแผนค่าที่จะขอ แสดงค่าที่ค้างอยู่ทันที แล้วนำผลลัพธ์ที่โมดูล
  //      รายงานกลับมาไปใช้
  const plan = planTargetStep(targetShown.value, delta)
  if (!plan) return
  const opSeq = ++targetOpSeq
  targetPending.value = plan.next
  const outcome = await performTargetStep(plan.next, {
    setTarget: (reps) => setTarget(serverUrl.value, deviceCode.value, reps),
    getCurrent: () => getCurrent(serverUrl.value, deviceCode.value),
    isCurrent: () => opSeq === targetOpSeq,
    isDisposed: () => disposed,
  })
  switch (outcome.kind) {
    case 'stale':
      return
    case 'failed':
      targetPending.value = null
      return
    case 'confirmed':
      target.value = outcome.targetReps
      targetPending.value = null
      targetUnconfirmed.value = false
      return
    case 'unconfirmed':
      target.value = null
      targetPending.value = null
      targetUnconfirmed.value = true
      return
    default: {
      // All TargetStepOutcome kinds must be handled here; adding a new kind to the union
      // will cause a compile error at this line, which is intentional.
      // [TH] ต้องจัดการกับ TargetStepOutcome ทุกชนิดที่นี่ ถ้าเพิ่มชนิดใหม่เข้ามา
      //      คอมไพเลอร์จะหยุดที่บรรทัดนี้ ซึ่งเป็นเจตนาโดยมีจุดประสงค์
      const _exhaustive: never = outcome
      return _exhaustive
    }
  }
}

async function start() {
  errorMsg.value = ''
  if (!serverUrl.value) {
    errorMsg.value = 'ยังไม่ได้ตั้งค่าที่อยู่เซิร์ฟเวอร์ (ให้เจ้าหน้าที่ตั้งค่าในเมนูตั้งค่า)'
    return
  }
  if (!deviceCode.value) {
    errorMsg.value = 'ยังไม่ได้ตั้งรหัสเครื่อง (ให้เจ้าหน้าที่ตั้งค่าในเมนูตั้งค่า)'
    return
  }
  // Step 2's number goes out only when it was seeded from a learned target. An
  // unlearned target sends no body: device.ts leaves whatever the machine
  // already holds untouched, rather than us guessing and overwriting it.
  // [TH] ส่งตัวเลขจากขั้นที่ 2 ก็ต่อเมื่อตั้งต้นจากค่าเป้าหมายที่รู้จริงเท่านั้น
  //      ถ้ายังไม่รู้ค่าจะไม่ส่งค่าไปเลย เครื่องจะใช้ค่าที่มันถืออยู่เดิม แทนที่แอปจะเดาแล้วเขียนทับ
  await commitStart(repsKnown.value ? confirmValue.value : undefined)
}

// Seeds step 2 from the machine's real target, but only when that target is a
// baseline we can vouch for (canOpenConfirm says no before any value has been
// learned or while a stepTarget() edit is still in flight).
// [TH] ตั้งต้นขั้นที่ 2 จากค่าเป้าหมายจริงของเครื่อง เฉพาะเมื่อเชื่อถือได้
//      (canOpenConfirm ตอบว่าไม่ได้ถ้ายังไม่เคยรู้ค่า หรือการแก้ไขจาก stepTarget() ยังค้างอยู่)
function seedReps() {
  if (repsKnown.value || !canOpenConfirm(target.value, targetPending.value)) return
  confirmValue.value = confirmSeed(target.value)
  repsKnown.value = true
}

function goStep(n: 1 | 2 | 3) {
  if (n === 2) seedReps()
  step.value = n
}

// The target can arrive after the patient already reached step 2 (slow network).
// [TH] ค่าเป้าหมายอาจมาถึงหลังจากผู้ป่วยไปถึงขั้นที่ 2 แล้ว (เครือข่ายช้า)
watch(target, () => {
  if (step.value >= 2) seedReps()
})

// Queues the start. Only step 2 ever supplies a defined number, and it goes
// straight to queueStart — never to setTarget — so the choice stays scoped to
// this one session.
// [TH] เข้าคิวคำสั่งเริ่ม มีแต่ขั้นที่ 2 ที่ส่งตัวเลขจริงมา และไปที่ queueStart ตรงๆ ไม่ผ่าน setTarget
//      ทางเลือกจึงมีผลแค่เซสชันนี้เซสชันเดียว
async function commitStart(targetReps: number | undefined) {
  phase.value = 'starting'
  stopPending.value = false
  stopFailed = false
  attachAvailable.value = false
  const gen = cancelGen
  startRequestPending.value = true
  try {
    await queueStart(serverUrl.value, deviceCode.value, targetReps)
    if (gen !== cancelGen || disposed) {
      // L2: Cancel (or leaving the screen) came first, but the START landed
      // anyway. Withdraw it now so the leg cannot lift later.
      // [TH] ผู้ใช้กดยกเลิกก่อน แต่คำสั่งเริ่มไปถึงเซิร์ฟเวอร์แล้ว จึงยกเลิกซ้ำทันที เครื่องจะได้ไม่ยกขาทีหลัง
      if (disposed) void queueStop(serverUrl.value, deviceCode.value).catch(() => {})
      else await cancelStart()
      return
    }
    startPolling()
  } catch (e) {
    if (disposed || gen !== cancelGen) {
      if (e instanceof DeviceError && e.kind === 'unreachable') {
        if (disposed) void queueStop(serverUrl.value, deviceCode.value).catch(() => {})
        else await cancelStart()
      }
      return
    }
    phase.value = 'before'
    if (e instanceof DeviceError && e.kind === 'busy') {
      errorMsg.value = 'เครื่องกำลังทำงานอยู่แล้ว'
      attachAvailable.value = true
    } else if (e instanceof DeviceError && e.kind === 'no-device') {
      errorMsg.value = 'ยังไม่ได้ตั้งรหัสเครื่อง (ให้เจ้าหน้าที่ตั้งค่าในเมนูตั้งค่า)'
    } else {
      // A timed-out POST can still have reached the server.
      phase.value = 'starting'
      errorMsg.value = 'ยังยืนยันคำสั่งเริ่มไม่ได้ กดยกเลิกได้หรือตรวจสอบที่เครื่อง'
      startPolling()
    }
  } finally {
    startRequestPending.value = false
  }
}

function stepConfirm(delta: number) {
  confirmValue.value = planConfirmStep(confirmValue.value, delta)
}

function attach() {
  errorMsg.value = ''
  attachAvailable.value = false
  phase.value = 'running'
  startPolling()
}

async function stop() {
  // STOP returns its session ID directly, even before the first status poll.
  // [TH] ส่งหยุดทันที ไม่ต้องรออ่านสถานะก่อน
  stopPolling()
  const gen = pollGen
  stopPending.value = true
  stopFailed = false
  try {
    const stoppedId = await queueStop(serverUrl.value, deviceCode.value)
    if (disposed || gen !== pollGen) return
    if (sessionId.value === null && stoppedId) sessionId.value = stoppedId
  } catch (err) {
    if (disposed || gen !== pollGen) return
    // A conflict (kind 'idle') means nothing was running (already over). Any other failure
    // means the stop may not have reached the machine: stay on the running
    // screen, keep polling, let the user retry.
    // [TH] ขัดแย้ง = ไม่มีอะไรทำงานอยู่แล้ว ล้มเหลวแบบอื่น = คำสั่งอาจไม่ถึงเครื่อง ให้อยู่หน้าเดิมและลองใหม่ได้
    if (!(err instanceof DeviceError && err.kind === 'idle')) {
      stopFailed = true
      errorMsg.value = 'ยังยืนยันการหยุดเครื่องไม่ได้ กดหยุดอีกครั้ง'
      if (phase.value !== 'running') phase.value = 'running'
      startPolling()
      return
    }
  }
  errorMsg.value = ''
  // The stop is queued; wait for the device to report idle before the finish flow.
  // [TH] เข้าคิวคำสั่งหยุดแล้ว รอให้เครื่องรายงานว่าว่างก่อนจึงไปหน้าสรุป
  startPolling()
}

async function save() {
  if (painBefore.value === null || painAfter.value === null || saving.value) return
  saving.value = true
  try {
    await painLogStore.add({
      sessionId: sessionId.value,
      recordedAt: new Date().toISOString(),
      painBefore: painBefore.value,
      painAfter: painAfter.value,
    })
    // Queued first so a failed claim is retried by the next sync instead of lost.
    // [TH] เข้าคิวก่อน ถ้าผูกไม่สำเร็จ การซิงก์ครั้งถัดไปจะลองใหม่ ไม่หายไปเฉยๆ
    const code = profileStore.profile?.patientCode
    if (sessionId.value && code) {
      const scores = shareScores.value && canShare.value
        ? { deviceId: deviceCode.value, before: painBefore.value, after: painAfter.value }
        : undefined
      await queueClaim(sessionId.value, code, serverUrl.value, scores)
    }
    if (serverUrl.value) {
      try {
        await flushClaims(serverUrl.value)
      } catch {
        // best-effort: anything left stays queued, local log is saved
      }
    }
  } catch {
    saving.value = false
    errorMsg.value = 'บันทึกไม่สำเร็จ กรุณาลองใหม่'
    return
  }
  router.replace({ name: 'records' })
}

onMounted(async () => {
  // Step 3 shows the guide's strap picture (step id "strap-leg"); no picture is fine.
  // [TH] ขั้นที่ 3 ใช้รูปรัดสายที่ขา (ขั้นตอน id "strap-leg") จากหน้าวิธีใช้เครื่อง ถ้าไม่มีก็ไม่แสดงรูป
  void loadDeviceGuide()
    .then((g) => (wearImage.value = g.steps.find((s) => s.id === 'strap-leg')?.image ?? null))
    .catch(() => {})
  if (!serverUrl.value || !deviceCode.value) return
  try {
    const cur = await getCurrent(serverUrl.value, deviceCode.value)
    if (disposed) return
    // Learn the machine's real target before the user ever presses start, so
    // the pre-start stepper shows the truth and start() has a real value to
    // carry through instead of guessing.
    // [TH] เรียนรู้ค่าเป้าหมายจริงของเครื่องก่อนที่ผู้ใช้จะกดเริ่ม ตัวเลขบนหน้าจอก่อนเริ่ม
    //      จะได้ตรงกับความจริง และตอนกดเริ่มก็มีค่าจริงให้ส่งไป ไม่ต้องเดา
    target.value = cur.targetReps
    targetUnconfirmed.value = false
    if (cur.state === 'running' && phase.value === 'before') attachAvailable.value = true
  } catch {
    // probe is best-effort; start() reports connection errors. target stays
    // null (unknown) — the stepper is disabled and start() sends no body.
    // [TH] การตรวจสอบครั้งนี้พลาดได้ไม่เป็นไร start() จะแจ้งปัญหาการเชื่อมต่อเอง
    //      ค่าเป้าหมายจะยังคงเป็น null (ไม่ทราบ) ปุ่มปรับจะถูกปิด และ start() จะไม่ส่งค่านี้ไป
  }
})

onUnmounted(() => {
  disposed = true
  // L2: leaving while a START is pending must not leave it queued.
  // [TH] ออกจากหน้าตอนคำสั่งเริ่มยังค้าง ต้องไม่ปล่อยให้ค้างในคิว
  if (phase.value === 'starting' && serverUrl.value && deviceCode.value) {
    void queueStop(serverUrl.value, deviceCode.value).catch(() => {})
  }
  stopPolling()
})
</script>

<template>
  <main class="page flow">
    <template v-if="phase === 'before' || phase === 'starting'">
      <StepBar :current="step" :total="3" :label="`ขั้นที่ ${step} จาก 3`" />

      <template v-if="step === 1">
        <h2 class="ask">ตอนนี้ปวดเข่าแค่ไหน?</h2>
        <PainScale v-model="painBefore" />
      </template>

      <template v-else-if="step === 2">
        <h2 class="ask">ทำกี่รอบดี?</h2>
        <template v-if="repsKnown">
          <p class="note">เลือกเฉพาะครั้งนี้ เครื่องจะไม่จำค่านี้</p>
          <div class="big-stepper">
            <button
              class="round"
              aria-label="ลดจำนวนรอบ"
              :disabled="confirmValue === 0"
              @click="stepConfirm(-1)"
            >
              −
            </button>
            <p class="big-num" aria-live="polite">
              {{ confirmLabel }}<span v-if="confirmValue > 0">รอบ</span>
            </p>
            <button
              class="round"
              aria-label="เพิ่มจำนวนรอบ"
              :disabled="confirmValue === 99"
              @click="stepConfirm(1)"
            >
              +
            </button>
          </div>
        </template>
        <p v-else class="note">ยังไม่ทราบจำนวนรอบของเครื่อง เครื่องจะใช้ค่าที่ตั้งไว้</p>
      </template>

      <template v-else>
        <h2 class="ask">พร้อมเริ่มแล้ว</h2>
        <img v-if="wearImage" :src="wearImage" alt="การสวมอุปกรณ์ที่ขา" class="wear" />
        <p class="wear-text">สวมอุปกรณ์ที่ขาให้เรียบร้อย แล้วกดเริ่ม</p>
        <dl class="summary">
          <div>
            <dt>ปวดก่อนเริ่ม</dt>
            <dd>{{ painBefore }} / 10</dd>
            <button
              class="edit"
              aria-label="แก้ความปวดก่อนเริ่ม"
              :disabled="phase === 'starting'"
              @click="goStep(1)"
            >
              <AppIcon name="pencil" />
            </button>
          </div>
          <div>
            <dt>จำนวน</dt>
            <dd>
              {{
                repsKnown
                  ? confirmValue > 0
                    ? `${confirmValue} รอบ`
                    : 'ไม่จำกัด'
                  : 'ค่าที่ตั้งไว้'
              }}
            </dd>
            <button
              class="edit"
              aria-label="แก้จำนวนรอบ"
              :disabled="phase === 'starting'"
              @click="goStep(2)"
            >
              <AppIcon name="pencil" />
            </button>
          </div>
        </dl>
      </template>

      <div class="actions">
        <p v-if="phase === 'starting' && connLost" class="hint">กำลังเชื่อมต่อ…</p>
        <p v-if="errorMsg" class="error">{{ errorMsg }}</p>
        <button
          v-if="attachAvailable"
          class="wide"
          :disabled="painBefore === null || phase === 'starting'"
          @click="attach"
        >
          <AppIcon name="play" /> เข้าร่วมเซสชันที่กำลังทำงานอยู่
        </button>
        <button
          v-if="step < 3"
          class="primary wide"
          :disabled="step === 1 && painBefore === null"
          @click="goStep(step === 1 ? 2 : 3)"
        >
          ถัดไป
        </button>
        <template v-else>
          <button class="primary wide" :disabled="phase === 'starting' || startRequestPending" @click="start">
            <AppIcon name="play" />
            {{ phase === 'starting' ? 'กำลังสั่งเครื่อง...' : 'สั่งเครื่องเริ่มทำงาน' }}
          </button>
          <button v-if="phase === 'starting'" class="secondary wide" @click="cancelStart">
            ยกเลิกคำสั่งเริ่ม
          </button>
        </template>
      </div>
    </template>

    <template v-else-if="phase === 'running'">
      <div class="clock-ring">
        <svg viewBox="0 0 120 120" aria-hidden="true">
          <circle class="track" cx="60" cy="60" r="54" />
          <circle
            class="arc"
            cx="60"
            cy="60"
            r="54"
            pathLength="100"
            :stroke-dasharray="`${ringPct} 100`"
          />
        </svg>
        <p class="clock">{{ clock }}</p>
      </div>
      <p class="reps">
        รอบที่
        <Transition name="pop" mode="out-in">
          <span :key="reps" class="reps-num">{{ reps }}</span>
        </Transition>
        <span v-if="targetShown !== null && targetShown > 0"> จาก {{ targetShown }}</span>
      </p>
      <p v-if="!otherRun && !stopPending" class="hint">
        {{ connLost ? 'กำลังเชื่อมต่อ…' : 'เครื่องกำลังทำงาน บริหารเข่าตามจังหวะของอุปกรณ์' }}
      </p>
      <TargetStepper v-if="!connLost && !otherRun && !stopPending" :value="targetShown" :label="targetLabel" @step="stepTarget" />
      <div class="actions">
        <p v-if="errorMsg" class="error">{{ errorMsg }}</p>
        <p v-else-if="stopPending" class="hint">กำลังรอเครื่องยืนยันการหยุด</p>
        <button class="accent wide stop" @click="stop">
          <AppIcon name="stop" /> สั่งเครื่องหยุด
        </button>
      </div>
    </template>

    <template v-else>
      <ConfettiBurst />
      <div v-if="reps > 0" class="done">
        <span class="done-tick"><AppIcon name="check" /></span>
        <div>
          <p class="done-title">{{ doneTitle }}</p>
          <p v-if="doneTime" class="done-time">{{ doneTime }}</p>
        </div>
      </div>
      <h2 class="ask">หลังออกกำลังกาย ปวดเข่าแค่ไหน?</h2>
      <PainScale v-model="painAfter" />
      <label v-if="canShare" class="share-scores">
        <input type="checkbox" v-model="shareScores" :disabled="saving" />
        <span>ส่งคะแนนก่อนและหลังรอบนี้ไปเก็บบนเซิร์ฟเวอร์ ให้ AI สรุปเป็นเสียงแก่ผู้ใช้เครื่องนี้ได้</span>
      </label>
      <div class="actions">
        <p v-if="errorMsg" class="error">{{ errorMsg }}</p>
        <button class="primary wide" :disabled="painAfter === null || saving" @click="save">
          <AppIcon name="check" /> บันทึกผล
        </button>
      </div>
    </template>
  </main>
</template>

<style scoped>
.share-scores { display: flex; align-items: center; gap: 12px; padding: 12px 0; }
.share-scores input { width: 24px; height: 24px; flex: none; }
/* [TH] วงแหวนความคืบหน้า: เส้นสีเขียวเติมตามจำนวนรอบที่ทำได้ เวลาอยู่ตรงกลาง */
/* Progress ring: the teal arc fills with reps done; the clock sits in the middle. */
.clock-ring {
  position: relative;
  width: min(12.5rem, 62vw);
  aspect-ratio: 1;
  margin: 0.5rem auto 0.75rem;
  display: flex;
  align-items: center;
  justify-content: center;
}

.clock-ring svg {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  transform: rotate(-90deg);
}

.clock-ring circle {
  fill: none;
  stroke-width: 9;
}

.track {
  stroke: var(--c-primary-wash);
}

.arc {
  stroke: var(--c-primary);
  stroke-linecap: round;
}

.clock {
  position: relative;
  font-size: 3.25rem;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  line-height: 1;
}

.reps-num {
  display: inline-block;
  font-weight: 700;
  color: var(--c-primary);
}

@media (prefers-reduced-motion: no-preference) {
  .arc {
    transition: stroke-dasharray 0.6s ease-out;
  }

  .pop-enter-active {
    animation: rep-pop 0.3s ease-out;
  }

  @keyframes rep-pop {
    0% {
      transform: scale(1.6);
    }
    100% {
      transform: scale(1);
    }
  }
}

.reps {
  font-size: 1.5rem;
  text-align: center;
  font-variant-numeric: tabular-nums;
  margin-bottom: 0.5rem;
}

.hint {
  text-align: center;
  color: var(--c-muted);
  margin-bottom: 1.5rem;
}

.error {
  margin-bottom: 0.75rem;
}

.wide {
  width: 100%;
  font-size: 1.2rem;
  min-height: 4rem;
  margin-bottom: 0.625rem;
}

/* [TH] ปุ่มหลักอยู่ล่างจอเสมอ ใกล้นิ้วโป้ง */
/* The main button sits at the bottom of the screen, near the thumb. */
.flow {
  display: flex;
  flex-direction: column;
  min-height: calc(100dvh - 4rem);
  padding-bottom: 1rem;
}

/* [TH] ติดขอบล่างจอ ปุ่มหยุดจึงมองเห็นเสมอแม้เนื้อหายาวกว่าจอ */
/* Sticky, so the stop button stays on screen even when content runs long. */
.actions {
  position: sticky;
  bottom: 0;
  margin-top: auto;
  padding-top: 0.75rem;
  background: var(--c-bg);
}

.ask {
  font-size: 1.5rem;
  margin-bottom: 0.75rem;
}

.note {
  color: var(--c-muted);
  margin-bottom: 1rem;
}

.big-stepper {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 0.5rem;
  margin-top: 1rem;
}

.round {
  flex-shrink: 0;
  width: 4rem;
  height: 4rem;
  padding: 0;
  border-radius: 50%;
  border-color: var(--c-primary);
  color: var(--c-primary-dark);
  font-size: 2rem;
}

.big-num {
  display: flex;
  flex-direction: column;
  align-items: center;
  font-size: 3.5rem;
  font-weight: 700;
  line-height: 1.1;
  font-variant-numeric: tabular-nums;
}

.big-num span {
  font-size: 1.2rem;
  font-weight: 600;
}

.wear {
  width: 100%;
  border-radius: 0.875rem;
  background: var(--c-primary-wash);
  margin-bottom: 0.75rem;
}

.wear-text {
  font-weight: 500;
  margin-bottom: 0.5rem;
}

.summary div {
  display: flex;
  align-items: center;
  gap: 0.75rem;
  padding: 0.25rem 0;
}

.summary div + div {
  border-top: 1px solid var(--c-border);
}

.summary dt {
  flex: 1;
  color: var(--c-muted);
}

.summary dd {
  margin: 0;
  font-weight: 600;
}

.edit {
  width: 3rem;
  padding: 0;
  border-color: transparent;
  background: transparent;
  color: var(--c-primary);
}

.stop {
  min-height: 4.5rem;
  font-size: 1.3rem;
}

.done {
  display: flex;
  align-items: center;
  gap: 0.75rem;
  padding: 0.75rem 1rem;
  margin-bottom: 1.25rem;
  border-radius: 0.875rem;
  background: var(--c-primary-wash);
}

.done-tick {
  display: flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  width: 2.5rem;
  height: 2.5rem;
  border-radius: 50%;
  background: var(--c-primary);
  color: #fff;
}

.done-title {
  font-weight: 700;
  font-size: 1.15rem;
  color: var(--c-primary-dark);
}

.done-time {
  color: var(--c-muted);
  font-size: 0.9rem;
}
</style>
