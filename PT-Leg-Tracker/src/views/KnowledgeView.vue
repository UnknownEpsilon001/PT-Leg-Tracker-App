<script setup lang="ts">
// หน้าความรู้: แสดงหัวข้อและบทความเรื่องข้อเข่าเสื่อม แตะเพื่ออ่านรายละเอียด เรื่องที่อ่านแล้วมีเครื่องหมายถูก
// Knowledge screen: lists knee-OA topics and articles; tap to read. Read articles get a tick.
import { onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import AppIcon from '@/components/AppIcon.vue'
import { loadKnowledgeContent, type KnowledgeSection } from '@/lib/content'
import { loadJson } from '@/lib/storage'

const router = useRouter()
const sections = ref<KnowledgeSection[]>([])
const read = ref<Record<string, boolean>>({})
const loading = ref(true)
const contentError = ref(false)

onMounted(async () => {
  // ArticleView marks an article read in contentProgress when it opens.
  // [TH] ArticleView บันทึกว่าอ่านแล้วใน contentProgress ตอนเปิดบทความ
  read.value = await loadJson<Record<string, boolean>>('contentProgress', {})
  try {
    sections.value = (await loadKnowledgeContent()).sections
  } catch {
    contentError.value = true
  } finally {
    loading.value = false
  }
})
</script>

<template>
  <main class="page">
    <p v-if="loading">กำลังโหลดเนื้อหา…</p>
    <p v-else-if="contentError" class="error">
      โหลดเนื้อหาไม่สำเร็จ กรุณาตรวจสอบ public/editable-content/README.md
    </p>
    <template v-else>
      <section v-for="section in sections" :key="section.id">
        <h2>{{ section.title }}</h2>
        <button
          v-for="a in section.articles"
          :key="a.id"
          class="item"
          @click="router.push({ name: 'article', params: { id: a.id } })"
        >
          <img v-if="a.image" :src="a.image" alt="" class="thumb" />
          <span class="title">{{ a.title }}</span>
          <span v-if="read[a.id]" class="read" aria-label="อ่านแล้ว"><AppIcon name="check" /></span>
        </button>
      </section>
    </template>
  </main>
</template>

<style scoped>
h2 {
  margin: 1rem 0 0.5rem;
  font-size: 1rem;
  color: var(--c-muted);
}

section:first-child h2 {
  margin-top: 0;
}

.item {
  width: 100%;
  min-height: 4.5rem;
  margin-bottom: 0.6rem;
  padding: 0.5rem 0.75rem 0.5rem 0.5rem;
  justify-content: flex-start;
  gap: 0.75rem;
  border-width: 1px;
  border-radius: 1rem;
  text-align: left;
  font-size: 1.05rem;
  font-weight: 500;
}

/* [TH] ภาพย่อหน้าหัวข้อ ให้ผู้สูงอายุจำหัวข้อได้จากภาพ */
/* Thumbnail so elderly users can recognise a topic by its picture. */
.thumb {
  flex-shrink: 0;
  width: 4.5rem;
  height: 3.4rem;
  object-fit: cover;
  border-radius: 0.6rem;
  background: var(--c-primary-wash);
}

.title {
  flex: 1;
  overflow-wrap: anywhere;
}

.read {
  display: flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  width: 1.6rem;
  height: 1.6rem;
  border-radius: 50%;
  background: var(--c-primary);
  color: #fff;
  font-size: 0.8rem;
}
</style>
