<script setup lang="ts">
// ปุ่มไมค์ลอยทุกหน้า แตะครั้งเดียวเพื่อคุยกับผู้ช่วย AI แบบไม่ต้องกดค้าง และแผงแชตด้านล่างแสดงบทสนทนา
// Floating mic on every screen: one tap opens a hands-free conversation with the
// AI assistant, and a bottom panel shows it as chat bubbles.
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import AppIcon from '@/components/AppIcon.vue'
import { useSettingsStore } from '@/stores/settings'
import { ERROR_TEXT, VoiceSession, voiceUrl, type Bubble, type VoiceStatus } from '@/lib/voice'

const route = useRoute()
const settings = useSettingsStore()

const status = ref<VoiceStatus>('closed')
const bubbles = ref<Bubble[]>([])
const error = ref('')
const panelOpen = ref(false)
const list = ref<HTMLElement>()
let session: VoiceSession | undefined

const talking = computed(() => status.value !== 'closed')
const statusText = computed(
  () =>
    ({
      connecting: 'กำลังเชื่อมต่อ…',
      listening: 'กำลังฟัง… พูดได้เลย',
      speaking: 'ผู้ช่วยกำลังพูด',
      closed: 'จบการสนทนาแล้ว',
    })[status.value],
)

function startTalk() {
  session?.stop()
  bubbles.value = []
  error.value = ''
  panelOpen.value = true
  if (!settings.settings.serverUrl.trim()) {
    error.value = 'ตั้งค่าที่อยู่เซิร์ฟเวอร์ก่อนใช้ผู้ช่วย AI'
    return
  }
  // Only the newest conversation may touch the panel: an old one still
  // closing would otherwise mark the new one as ended.
  // [TH] ให้เฉพาะบทสนทนาล่าสุดอัปเดตแผงได้ บทสนทนาเก่าที่กำลังปิดจะได้ไม่ไปทำให้บทใหม่ดูเหมือนจบแล้ว
  const mine: VoiceSession = new VoiceSession(
    voiceUrl(settings.settings.serverUrl, settings.settings.deviceCode, settings.settings.apiToken),
    {
      status: (s) => mine === session && (status.value = s),
      bubbles: (b) => mine === session && (bubbles.value = b),
      error: (code) =>
        mine === session && (error.value = ERROR_TEXT[code] ?? ERROR_TEXT.connect!),
    },
  )
  session = mine
  void mine.start()
}

function toggle() {
  if (talking.value) session?.stop()
  else startTalk()
}

function closePanel() {
  session?.stop()
  panelOpen.value = false
}

// Keep the newest line in view as the conversation grows.
// [TH] เลื่อนให้เห็นข้อความล่าสุดเสมอเมื่อบทสนทนายาวขึ้น
watch(bubbles, async () => {
  await nextTick()
  list.value?.scrollTo({ top: list.value.scrollHeight })
})

onBeforeUnmount(() => session?.stop())
</script>

<template>
  <div v-if="route.name !== 'setup'">
    <Transition name="sheet">
      <section v-if="panelOpen" class="sheet" aria-live="polite" aria-label="ผู้ช่วย AI">
        <header>
          <span class="dot" :class="status" aria-hidden="true" />
          <h2>{{ statusText }}</h2>
          <button class="close" aria-label="ปิดผู้ช่วย" @click="closePanel">
            <AppIcon name="x" />
          </button>
        </header>
        <div ref="list" class="bubbles">
          <p v-if="!bubbles.length && !error" class="hint">
            ถามได้เลย เช่น "เหลืออีกกี่รอบ" หรือ "หยุดเครื่อง"
          </p>
          <p v-for="(b, i) in bubbles" :key="i" class="bubble" :class="b.role">{{ b.text }}</p>
          <p v-if="error" class="error">{{ error }}</p>
        </div>
      </section>
    </Transition>
    <button
      class="mic"
      :class="{ live: talking }"
      :aria-label="talking ? 'จบการสนทนากับผู้ช่วย' : 'คุยกับผู้ช่วย AI'"
      @click="toggle"
    >
      <AppIcon :name="talking ? 'stop' : 'mic'" />
    </button>
  </div>
</template>

<style scoped>
.mic {
  position: fixed;
  right: 1rem;
  bottom: calc(1rem + env(safe-area-inset-bottom));
  z-index: 30;
  width: 3.75rem;
  height: 3.75rem;
  padding: 0;
  border-radius: 50%;
  border: 0;
  background: var(--c-primary);
  color: #fff;
  font-size: 1.3rem;
  box-shadow: 0 4px 14px rgb(0 0 0 / 0.25);
}

.mic.live {
  background: var(--c-accent);
  animation: pulse 1.6s ease-in-out infinite;
}

@keyframes pulse {
  50% {
    box-shadow: 0 0 0 0.6rem rgb(178 58 46 / 0.2);
  }
}

.sheet {
  position: fixed;
  left: 0;
  right: 0;
  bottom: 0;
  z-index: 20;
  max-height: 55vh;
  display: flex;
  flex-direction: column;
  background: var(--c-card);
  border-top: 2px solid var(--c-border);
  border-radius: 1rem 1rem 0 0;
  box-shadow: 0 -6px 20px rgb(0 0 0 / 0.12);
  padding-bottom: calc(5.5rem + env(safe-area-inset-bottom)); /* room for the mic */
}

header {
  display: flex;
  align-items: center;
  gap: 0.6rem;
  padding: 0.6rem 0.5rem 0.4rem 1rem;
}

header h2 {
  flex: 1;
  font-size: 1.05rem;
}

.close {
  background: transparent;
  border-color: transparent;
  color: var(--c-muted);
}

.dot {
  width: 0.8rem;
  height: 0.8rem;
  border-radius: 50%;
  background: var(--c-muted);
}

.dot.listening {
  background: var(--c-primary);
  animation: blink 1.2s ease-in-out infinite;
}

.dot.speaking {
  background: var(--c-accent);
}

@keyframes blink {
  50% {
    opacity: 0.3;
  }
}

.bubbles {
  overflow-y: auto;
  padding: 0.25rem 1rem;
  display: flex;
  flex-direction: column;
  gap: 0.5rem;
}

.bubble {
  max-width: 85%;
  padding: 0.5rem 0.8rem;
  border-radius: 1rem;
  overflow-wrap: anywhere;
}

.bubble.user {
  align-self: flex-end;
  background: var(--c-primary-wash);
  border-bottom-right-radius: 0.25rem;
}

.bubble.ai {
  align-self: flex-start;
  border: 2px solid var(--c-border);
  border-bottom-left-radius: 0.25rem;
}

.hint {
  color: var(--c-muted);
}

.error {
  color: var(--c-error);
  font-weight: 600;
}

.sheet-enter-active,
.sheet-leave-active {
  transition: transform 0.2s ease;
}

.sheet-enter-from,
.sheet-leave-to {
  transform: translateY(100%);
}

@media (prefers-reduced-motion: reduce) {
  .mic.live,
  .dot.listening {
    animation: none;
  }
}
</style>
