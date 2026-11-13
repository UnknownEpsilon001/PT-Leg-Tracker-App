<script setup lang="ts">
// แถบเลือกระดับความปวด 0-10 พร้อมไล่สีเขียว-แดงตามระดับ (ใช้ v-model)
// Pain-level picker 0-10 with a green-to-red color ramp; two-way bound via v-model.
import { painColor } from '@/lib/pain'

defineProps<{ modelValue: number | null }>()
defineEmits<{ 'update:modelValue': [value: number] }>()
</script>

<template>
  <div>
    <div class="scale">
      <button
        v-for="n in 11"
        :key="n - 1"
        :class="{ selected: modelValue === n - 1 }"
        :style="
          modelValue === n - 1
            ? { background: painColor(n - 1), borderColor: painColor(n - 1), color: '#fff' }
            : { borderColor: painColor(n - 1), color: painColor(n - 1) }
        "
        @click="$emit('update:modelValue', n - 1)"
      >
        {{ n - 1 }}
      </button>
    </div>
    <div class="ends">
      <span>ไม่ปวด</span>
      <span>ปวดมากที่สุด</span>
    </div>
  </div>
</template>

<style scoped>
.scale {
  display: grid;
  grid-template-columns: repeat(4, 1fr);
  gap: 0.5rem;
}

.scale button {
  min-height: 3.5rem;
  font-size: 1.4rem;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
  border-width: 2.5px;
  border-radius: 0.75rem;
  background: var(--c-card);
}

.ends {
  display: flex;
  justify-content: space-between;
  margin-top: 0.5rem;
  color: var(--c-muted);
  font-size: 1rem;
}
</style>
