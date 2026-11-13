<script setup lang="ts">
// หน้าบทความ: แสดงเนื้อหาบทความตาม id จาก URL (ปรับขนาด/ความคืบหน้าการอ่านเก็บในเครื่อง)
// Article screen: renders the article matching the URL id.
import { computed, onMounted, ref, watchEffect } from 'vue'
import { useRoute } from 'vue-router'
import { loadKnowledgeContent, type KnowledgeContent } from '@/lib/content'
import { loadJson, saveJson } from '@/lib/storage'

const route = useRoute()
const content = ref<KnowledgeContent | null>(null)
const loading = ref(true)
const contentError = ref(false)
const all = computed(() => content.value?.sections.flatMap((section) => section.articles) ?? [])
const index = computed(() => all.value.findIndex((item) => item.id === route.params.id))
const article = computed(() => all.value[index.value])
// The next topic in reading order, so the patient never has to go back to the list.
// [TH] เรื่องถัดไปตามลำดับ ผู้ป่วยจะได้ไม่ต้องย้อนกลับไปหน้ารายการ
const next = computed(() => all.value[index.value + 1])

onMounted(async () => {
  try {
    content.value = await loadKnowledgeContent()
  } catch {
    contentError.value = true
  } finally {
    loading.value = false
  }
})

watchEffect(async () => {
  const id = article.value?.id
  if (!id) return
  const progress = await loadJson<Record<string, boolean>>('contentProgress', {})
  if (!progress[id]) {
    progress[id] = true
    await saveJson('contentProgress', progress)
  }
})
</script>

<template>
  <main class="page">
    <p v-if="loading">กำลังโหลดเนื้อหา…</p>
    <p v-else-if="contentError" class="error">
      โหลดเนื้อหาไม่สำเร็จ กรุณาตรวจสอบ public/editable-content/README.md
    </p>
    <template v-else-if="article">
      <h1>{{ article.title }}</h1>
      <img v-if="article.image" :src="article.image" :alt="article.imageAlt" class="illus" />
      <p class="body">{{ article.body }}</p>
      <button
        v-if="next"
        class="next"
        @click="$router.replace({ name: 'article', params: { id: next.id } })"
      >
        <span class="next-label">เรื่องถัดไป</span>
        <span class="next-title">{{ next.title }}</span>
      </button>
    </template>
    <p v-else>ไม่พบเนื้อหา</p>
  </main>
</template>

<style scoped>
h1 {
  margin-bottom: 1rem;
}

.illus {
  display: block;
  width: 100%;
  margin-bottom: 1rem;
  border: 1.5px solid var(--c-border);
  border-radius: var(--radius-btn);
  background: var(--c-card);
}

.body {
  font-size: 1.15rem;
  line-height: 1.7;
  white-space: pre-line;
}

.next {
  width: 100%;
  flex-direction: column;
  align-items: flex-start;
  gap: 0;
  margin-top: 1.5rem;
  padding: 0.75rem 1rem;
  border-color: var(--c-primary);
  text-align: left;
}

.next-label {
  font-weight: 400;
  font-size: 0.85rem;
  color: var(--c-muted);
}

.next-title {
  font-size: 1.1rem;
  color: var(--c-primary-dark);
}
</style>
