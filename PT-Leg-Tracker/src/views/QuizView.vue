<script setup lang="ts">
// หน้าแบบทดสอบความรู้ (ก่อน/หลัง/ความพึงพอใจ): ทำทีละข้อ ให้คะแนน และบันทึกผล
// Quiz screen (pre/post/satisfaction): answer per question, score, and save the result.
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import AppIcon from '@/components/AppIcon.vue'
import StepBar from '@/components/StepBar.vue'
import { loadQuizContent, type QuizContent } from '@/lib/content'
import { scoreQuiz } from '@/lib/quiz'
import { useQuizStore } from '@/stores/quiz'

const route = useRoute()
const router = useRouter()
const store = useQuizStore()

const data = ref<QuizContent | null>(null)
const loading = ref(true)
const contentError = ref(false)
const quiz = computed(() => data.value?.quizzes.find((q) => q.id === route.params.quizId))
const LETTERS = ['ก', 'ข', 'ค', 'ง', 'จ', 'ฉ', 'ช', 'ซ']
const qIndex = ref(0)
const answers = ref<number[]>([])
const done = ref(false)
const finalScore = ref(0)

onMounted(async () => {
  try {
    data.value = await loadQuizContent()
  } catch {
    contentError.value = true
  } finally {
    loading.value = false
  }
})

watch(
  () => route.params.quizId,
  () => {
    qIndex.value = 0
    answers.value = []
    done.value = false
    finalScore.value = 0
  },
)

let submitting = false // a double-tap on the last choice must not save twice

async function answer(choiceIndex: number) {
  if (!quiz.value || submitting) return
  answers.value[qIndex.value] = choiceIndex
  if (qIndex.value < quiz.value.questions.length - 1) {
    qIndex.value++
    return
  }
  submitting = true
  finalScore.value = scoreQuiz(quiz.value.questions as { correctIndex?: number }[], answers.value)
  try {
    await store.addResult({
      quizId: quiz.value.id,
      answers: [...answers.value],
      score: finalScore.value,
      timestamp: new Date().toISOString(),
    })
    done.value = true
  } finally {
    submitting = false
  }
}
</script>

<template>
  <main class="page">
    <p v-if="loading">กำลังโหลดเนื้อหา…</p>
    <p v-else-if="contentError" class="error">
      โหลดเนื้อหาไม่สำเร็จ กรุณาตรวจสอบ public/editable-content/README.md
    </p>
    <p v-else-if="!quiz">ไม่พบแบบทดสอบ</p>

    <template v-else-if="!done">
      <StepBar
        :current="qIndex + 1"
        :total="quiz.questions.length"
        :label="`ข้อ ${qIndex + 1} จาก ${quiz.questions.length}`"
      />
      <h2 class="question">{{ quiz!.questions[qIndex]!.text }}</h2>
      <button
        v-for="(choice, i) in quiz!.questions[qIndex]!.choices"
        :key="i"
        class="choice"
        @click="answer(i)"
      >
        <span class="letter" aria-hidden="true">{{ LETTERS[i] }}</span>
        <span>{{ choice }}</span>
      </button>
    </template>

    <template v-else>
      <div class="done">
        <span class="tick"><AppIcon name="check" /></span>
        <h2>เสร็จเรียบร้อย ขอบคุณ</h2>
        <p v-if="quiz.id !== 'satisfaction'" class="score">
          ได้ {{ finalScore }} จาก {{ quiz.questions.length }} คะแนน
        </p>
      </div>
      <button class="primary wide" @click="router.replace({ name: 'home' })">กลับหน้าหลัก</button>
    </template>
  </main>
</template>

<style scoped>
.question {
  font-size: 1.4rem;
  margin-bottom: 1rem;
}

.choice {
  display: flex;
  justify-content: flex-start;
  gap: 0.75rem;
  width: 100%;
  text-align: left;
  font-size: 1.1rem;
  font-weight: 400;
  margin-bottom: 0.625rem;
  min-height: 3.75rem;
  padding: 0.6rem 1rem 0.6rem 0.6rem;
  overflow-wrap: anywhere;
}

/* [TH] ตัวอักษร ก ข ค ง หน้าคำตอบ ช่วยให้บอกกันได้ว่าเลือกข้อไหน */
/* Thai letters ก ข ค ง label each answer. */
.letter {
  display: flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  width: 2.25rem;
  height: 2.25rem;
  border-radius: 50%;
  background: var(--c-primary-wash);
  color: var(--c-primary-dark);
  font-weight: 600;
}

.done {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 0.5rem;
  text-align: center;
  padding: 3rem 0 2.5rem;
}

.tick {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 4.5rem;
  height: 4.5rem;
  border-radius: 50%;
  background: var(--c-primary);
  color: #fff;
  font-size: 2rem;
}

.done h2 {
  font-size: 1.5rem;
}

.score {
  font-size: 1.4rem;
  font-weight: 600;
  color: var(--c-primary);
}

.wide {
  width: 100%;
  min-height: 4rem;
}
</style>
