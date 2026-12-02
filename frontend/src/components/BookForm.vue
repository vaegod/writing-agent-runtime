<script setup lang="ts">
import { reactive, ref } from 'vue'
import DialogShell from './DialogShell.vue'
import type { Brief, ReviewMode } from '../types/runtime'

const props = defineProps<{ pending: boolean; error: string; mode: ReviewMode }>()
const emit = defineEmits<{ close: []; save: [string, Brief, ReviewMode] }>()
const form = reactive({ title: '', premise: '', genre: '', pov: '第一人称', chapter_count: 10, target_chars: 12000, max_total_chars: 18000 })
const mode = ref(props.mode)
function submit() {
  const { title, ...brief } = form
  emit('save', title.trim(), { ...brief, premise: brief.premise.trim() }, mode.value)
}
</script>

<template>
  <DialogShell title="新建作品" :locked="pending" @close="emit('close')">
    <form class="form" @submit.prevent="submit">
      <label>作品名称<input v-model="form.title" maxlength="100" placeholder="可以先填写暂定名" autofocus /></label>
      <label>核心构思<textarea v-model="form.premise" required maxlength="12000" rows="4" placeholder="故事从什么事件开始？" /></label>
      <div class="fields">
        <label>题材<input v-model="form.genre" /></label>
        <label>叙述视角<select v-model="form.pov"><option>第一人称</option><option>第三人称</option></select></label>
      </div>
      <div class="fields lengths">
        <label>章节数<input v-model.number="form.chapter_count" type="number" min="1" max="50" required /></label>
        <label>目标字数<input v-model.number="form.target_chars" type="number" min="100" :max="form.max_total_chars" required /></label>
        <label>全文字数上限<input v-model.number="form.max_total_chars" type="number" min="100" max="18000" required /></label>
      </div>
      <label>后续任务的审稿模式<select v-model="mode">
        <option value="single">单审稿</option>
        <option value="committee">V3 并行委员会</option>
      </select></label>
      <p v-if="error" class="error" role="alert">{{ error }}</p>
      <div class="actions"><button type="button" :disabled="pending" @click="emit('close')">取消</button>
        <button class="primary" :disabled="pending || !form.premise.trim()">创建作品</button></div>
    </form>
  </DialogShell>
</template>

<style scoped>
.fields{display:grid;grid-template-columns:1fr 1fr;gap:12px}.fields.lengths{grid-template-columns:repeat(3,minmax(0,1fr))}
</style>

