<script setup lang="ts">
import { ref } from 'vue'
import DialogShell from './DialogShell.vue'
import type { BookView, Job, Plan } from '../types/runtime'

const props = defineProps<{ view: BookView; active: Job | null; pending: boolean; error: string }>()
const emit = defineEmits<{ approve: [string, number, Plan?] }>()
const draft = ref<{ version: number; id: string; plan: Plan } | null>(null)

function editPlan() {
  if (!props.active || !props.view.book.plan) return
  draft.value = { version: props.view.book.version, id: props.active.id,
    plan: JSON.parse(JSON.stringify(props.view.book.plan)) as Plan }
}
</script>

<template>
  <section class="surface outline">
    <div class="section-title"><h2>故事大纲</h2><span class="pill" v-if="active?.status === 'waiting_author' && active.stage === 'approve'">等待作者确认</span></div>
    <p class="premise">{{ view.book.brief.premise }}</p>
    <template v-if="view.book.plan">
      <div v-if="view.plan_check.problems.length" class="warning">
        <strong>大纲待核对</strong><ul><li v-for="problem in view.plan_check.problems" :key="problem">{{ problem }}</li></ul>
      </div>
      <div v-if="active?.status === 'waiting_author' && active.stage === 'approve'" class="actions confirm">
        <button :disabled="pending" @click="editPlan">编辑大纲</button>
        <button class="primary" :disabled="pending" @click="emit('approve', active.id, view.book.version)">确认并恢复写作</button>
      </div>
      <h3>{{ view.book.plan.title }}</h3>
      <p v-if="view.book.plan.lead">{{ view.book.plan.lead }}</p>
      <p v-if="view.book.plan.ending"><strong>结局</strong> {{ view.book.plan.ending }}</p>
      <ol class="plan-chapters">
        <li v-for="chapter in view.book.plan.chapters" :key="chapter.number">
          <span class="number">{{ String(chapter.number).padStart(2, '0') }}</span>
          <div><strong>{{ chapter.goal }}</strong>
            <p v-if="chapter.connection">{{ chapter.connection }}</p>
            <details v-if="chapter.scene_tasks?.length || chapter.scenes?.length">
              <summary>场景计划</summary>
              <ul v-if="chapter.scene_tasks?.length"><li v-for="(scene, index) in chapter.scene_tasks" :key="index">{{ scene.event }}</li></ul>
              <ul v-else><li v-for="(scene, index) in chapter.scenes" :key="index">{{ scene }}</li></ul>
            </details>
          </div>
          <span class="muted chars">{{ chapter.target_chars }} 字</span>
        </li>
      </ol>
    </template>
    <p v-else class="muted">大纲尚未生成。发起规划后可在此确认章节安排。</p>
  </section>
  <DialogShell v-if="draft && active?.status === 'waiting_author'" title="编辑并确认大纲" :locked="pending" @close="draft = null">
    <form class="form" @submit.prevent="emit('approve', draft.id, draft.version, draft.plan)">
      <label>标题<input v-model="draft.plan.title" maxlength="100" required /></label>
      <label>导语<textarea v-model="draft.plan.lead" rows="3" /></label>
      <label>结局方向<textarea v-model="draft.plan.ending" rows="2" /></label>
      <label v-for="chapter in draft.plan.chapters" :key="chapter.number">
        第 {{ chapter.number }} 章目标<textarea v-model="chapter.goal" rows="2" required />
      </label>
      <p v-if="error" class="error">{{ error }}</p>
      <div class="actions"><button type="button" :disabled="pending" @click="draft = null">取消</button>
        <button class="primary" :disabled="pending">保存并恢复写作</button></div>
    </form>
  </DialogShell>
</template>

<style scoped>
.outline{padding:24px}.premise{white-space:pre-wrap;color:var(--muted)}.confirm{margin:16px 0}
.plan-chapters{list-style:none;padding:0;margin:20px 0 0}.plan-chapters>li{display:grid;grid-template-columns:36px 1fr auto;gap:10px;border-top:1px solid var(--line);padding:13px 0}
.plan-chapters p,.plan-chapters details{font-size:13px;color:var(--muted);margin:5px 0 0}.number,.chars{font-family:var(--mono);font-size:12px}
</style>

