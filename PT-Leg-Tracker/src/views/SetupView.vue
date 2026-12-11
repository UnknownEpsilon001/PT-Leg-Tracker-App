<script setup lang="ts">
// หน้าลงทะเบียน: กรอกชื่อ อายุ และรหัสผู้ป่วย เพื่อสร้างโปรไฟล์ครั้งแรกก่อนใช้แอป
// Registration screen: name, age, patient code to create the profile before using the app.
import { onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { useProfileStore } from '@/stores/profile'
import { useSessionsStore } from '@/stores/sessions'
import { usePainLogStore } from '@/stores/painlog'
import { useQuizStore } from '@/stores/quiz'
import AppIcon from '@/components/AppIcon.vue'
import { loadAppContent } from '@/lib/content'

const router = useRouter()
const store = useProfileStore()
const logo = ref<{ src: string; alt: string } | null>(null)

onMounted(async () => {
  try {
    const c = await loadAppContent()
    logo.value = { src: c.logo, alt: c.logoAlt }
  } catch {
    // no logo is fine here — ไม่มีโลโก้ก็ลงทะเบียนได้
  }
})

const name = ref(store.profile?.name ?? '')
const age = ref<number | null>(store.profile?.age ?? null)
const patientCode = ref(store.profile?.patientCode ?? '')
const error = ref('')

async function submit() {
  if (!name.value.trim() || !age.value || !patientCode.value.trim()) {
    error.value = 'กรุณากรอกข้อมูลให้ครบทุกช่อง'
    return
  }
  try {
    // L4: a different patient code is a different patient. Their local records,
    // pain logs and quiz answers must not show under the new code (shared phone).
    // [TH] รหัสผู้ป่วยใหม่ = ผู้ป่วยคนใหม่ ข้อมูลในเครื่องของคนเดิมต้องไม่โผล่ให้คนใหม่เห็น (โทรศัพท์ใช้ร่วมกัน)
    const prev = store.profile?.patientCode
    if (prev && prev !== patientCode.value.trim()) {
      await Promise.all([
        useSessionsStore().clear(),
        usePainLogStore().clear(),
        useQuizStore().clear(),
      ])
    }
    await store.save({
      name: name.value.trim(),
      age: age.value,
      patientCode: patientCode.value.trim(),
      createdAt: store.profile?.createdAt ?? new Date().toISOString(),
    })
    router.replace({ name: 'home' })
  } catch {
    error.value = 'บันทึกไม่สำเร็จ กรุณาลองใหม่'
  }
}
</script>

<template>
  <main class="page">
    <img v-if="logo" :src="logo.src" :alt="logo.alt" class="logo" />
    <h1>ลงทะเบียนผู้ใช้งาน</h1>
    <p>กรอกข้อมูลครั้งแรกเพียงครั้งเดียว</p>
    <div class="card">
      <label>ชื่อ-นามสกุล<input v-model="name" type="text" required /></label>
      <label>
        อายุ (ปี)<input v-model.number="age" type="number" min="1" max="120" required />
      </label>
      <label>
        รหัสผู้ป่วย (จากเจ้าหน้าที่)<input v-model="patientCode" type="text" required />
      </label>
      <p v-if="error" class="error">{{ error }}</p>
      <button class="primary wide" @click="submit"><AppIcon name="check" /> บันทึก</button>
    </div>
  </main>
</template>

<style scoped>
.logo {
  display: block;
  width: 7rem;
  margin: 0.5rem auto 0;
}

h1 {
  margin-top: 1rem;
}

/* [TH] ช่องที่ยังว่างมีกรอบสีเขียว ให้เห็นว่ายังต้องกรอกช่องไหน */
/* Empty fields get a teal outline so the patient sees what is left. */
input:invalid {
  border-color: var(--c-primary);
}

h1 + p {
  color: var(--c-muted);
  margin-bottom: 1.25rem;
}

label {
  display: block;
  margin-bottom: 1rem;
  font-weight: 600;
}

.error {
  margin-bottom: 0.75rem;
}

.wide {
  width: 100%;
  min-height: 4rem;
  font-size: 1.2rem;
}
</style>
