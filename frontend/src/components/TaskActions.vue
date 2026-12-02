<script setup lang="ts">
import { computed, ref } from 'vue'
import type { BookView, Job, JobKind, ReviewMode } from '../types/runtime'

const props = defineProps<{ view: BookView; active: Job | null; mode: ReviewMode; pending: boolean }>()
const emit = defineEmits<{ mode: [ReviewMode]; start: [JobKind, string, number[] | null] }>()
const instruction = ref('')
const restriction = ref('')
const validation = ref('')
const hasBody = computed(() => Boolean((props.view.candidate ?? props.view.accepted)?.chapters.length))

function start(kind: JobKind) {
  validation.value = ''
  let chapters: number[] | null = null
  if (kind === 'revise' && restriction.value.trim()) {
    chapters = [...new Set(restriction.value.trim().split(/[,，\s]+/).filter(Boolean).map(Number))]
    const existing = new Set((props.view.candidate ?? props.view.accepted)?.chapters.map(item => item.number))
    if (!chapters.length || chapters.some(number => !Number.isInteger(number) || !existing.has(number))) {
      validation.value = '请填写已有章号，多个章号用逗号分隔。'
      return
    }
    if (!instruction.value.trim()) {
      validation.value = '局部修订需要明确的作者要求。'
      return
    }
  }
  emit('start', kind, instruction.value.trim(), chapters)
}
</script>

<template>
  <section class="task-tools" aria-label="发起任务">
    <div class="tools-heading">
      <label class="strategy">审稿模式
        <select :value="mode" @change="emit('mode', ($event.target as HTMLSelectElement).value as ReviewMode)">
          <option value="single">单审稿</option>
          <option value="committee">V3 并行委员会</option>
        </select>
      </label>
      <div class="actions">
        <button :disabled="pending || !!active || !hasBody || !view.book.plan" @click="start('review')">整稿审查</button>
        <button :disabled="pending || !!active || !hasBody" @click="start('revise')">发起修订</button>
        <button class="primary" :disabled="pending || !!active" @click="start(hasBody ? 'continue' : 'write')">
          {{ hasBody ? '继续创作' : '开始规划' }} <span aria-hidden="true">→</span>
        </button>
      </div>
    </div>
    <details>
      <summary>本次任务要求</summary>
      <div class="fields">
        <label>写作或修订要求<textarea v-model="instruction" rows="2" placeholder="填写需要保留、调整或补充的内容" /></label>
        <label>仅修订指定章节<input v-model="restriction" placeholder="留空表示整稿，例如 2, 4" /></label>
      </div>
    </details>
    <p v-if="validation" class="error" role="alert">{{ validation }}</p>
    <p v-if="active" class="muted compact">当前作品有未结束的任务，请先处理该任务。</p>
  </section>
</template>

<style scoped>
.task-tools{border:1px solid var(--line);background:var(--paper);padding:13px 15px;border-radius:12px;margin-bottom:20px}
.tools-heading{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:10px}
.strategy{display:flex;align-items:center;gap:8px;font-size:12px;white-space:nowrap}
.strategy select{width:auto;min-width:9ch;font-size:13px}
.task-tools details{margin-top:10px;font-size:12px;color:var(--muted)}
.fields{display:grid;grid-template-columns:minmax(0,2fr) minmax(0,1fr);gap:12px;margin-top:9px}
.compact{font-size:11px;margin:5px 0 0}.error{margin-bottom:0}
@media(max-width:550px){.fields{grid-template-columns:1fr}.actions{gap:5px}}
</style>

