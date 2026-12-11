<script setup lang="ts">
// หน้าคณะผู้จัดทำ: ชื่อผู้ร่วมวิจัย ครูที่ปรึกษา และผู้รับรองโครงการ
// Credits screen: research team, advisors and the people who approved the project.
import { COLLEGE, CREDITS, PROJECT_TITLE } from '@/lib/credits'
</script>

<template>
  <main class="page">
    <p class="project">{{ PROJECT_TITLE }}</p>
    <p class="college">{{ COLLEGE }}</p>
    <section v-for="group in CREDITS" :key="group.title">
      <h2>{{ group.title }}</h2>
      <ul>
        <li v-for="p in group.people" :key="p.name">
          <span class="name">{{ p.name }}</span>
          <span v-if="p.role" class="role">{{ p.role }}</span>
        </li>
      </ul>
    </section>
  </main>
</template>

<style scoped>
.project {
  font-weight: 700;
  margin: 0.5rem 0 0.25rem;
}

.college {
  color: var(--c-muted);
  margin: 0 0 1rem;
}

h2 {
  margin: 1.25rem 0 0.5rem;
  font-size: 1rem;
  color: var(--c-muted);
}

ul {
  list-style: none;
  margin: 0;
  padding: 0;
}

li {
  display: flex;
  flex-direction: column;
  padding: 0.6rem 0;
  border-top: 1px solid var(--c-border);
}

.name {
  font-weight: 600;
}

.role {
  color: var(--c-muted);
  font-size: 0.9rem;
}
</style>
