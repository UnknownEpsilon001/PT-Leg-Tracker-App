<script setup lang="ts">
// แถบบอกขั้นตอน (เช่น ขั้นที่ 1 จาก 3) ใช้ร่วมกันในหน้าออกกำลังกาย วิธีใช้เครื่อง และแบบทดสอบ
// Step indicator shared by the exercise flow, device guide and quiz.
defineProps<{ current: number; total: number; label?: string }>()
</script>

<template>
  <div class="step-bar">
    <p v-if="label" class="step-label">{{ label }}</p>
    <div class="segments" aria-hidden="true">
      <span v-for="i in total" :key="i" :class="{ on: i <= current }"></span>
    </div>
  </div>
</template>

<style scoped>
.step-bar {
  margin-bottom: 1rem;
}

.step-label {
  color: var(--c-muted);
  font-weight: 600;
  font-size: 0.9rem;
  margin-bottom: 0.4rem;
  font-variant-numeric: tabular-nums;
}

.segments {
  display: flex;
  gap: 0.3rem;
}

.segments span {
  flex: 1;
  height: 0.4rem;
  border-radius: 0.2rem;
  background: var(--c-primary-wash);
}

.segments span.on {
  background: var(--c-primary);
}
</style>
