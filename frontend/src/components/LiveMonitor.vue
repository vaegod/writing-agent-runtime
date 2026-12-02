<script setup lang="ts">
import { computed } from 'vue'
import { activeStream, critics, duration, numeral, stageLabel, statusLabel, terminal } from '../types/presentation'
import type { ControlAction, Job, JobTrace, LiveEvent, Stage } from '../types/runtime'
import ToolLog from './ToolLog.vue'

const props = defineProps<{ job: Job | null; events: LiveEvent[]; trace: JobTrace | null; connection: string; pending: boolean }>()
const emit = defineEmits<{ control: [Job, ControlAction]; trace: [] }>()
const steps: { label: string; stages: Stage[] }[] = [
  { label: '规划', stages: ['plan', 'approve'] }, { label: '写作', stages: ['write', 'extract'] },
  { label: '审稿', stages: ['review'] }, { label: '修订', stages: ['repair'] }, { label: '交付', stages: ['finish'] },
]
const connectionLabel: Record<string, string> = {
  live: '实时连接', connecting: '连接中', reconnecting: '续传中', closed: '流已关闭', off: '未选择任务',
}
const selectedStage = computed(() => props.job?.stage)
const stagesSeen = computed(() => {
  const visited = new Set(props.trace?.spans.filter(span => span.kind === 'stage' && span.ended_at !== null).map(span => span.stage))
  for (const event of props.events) {
    if (event.kind === 'stage_changed' && event.payload?.from_stage) visited.add(event.payload.from_stage)
    if (event.kind === 'stage_finished' && event.stage) visited.add(event.stage)
  }
  return visited
})
const budget = computed(() => [...props.events].reverse().find(event => event.kind === 'budget_changed')?.payload?.current
  ?? props.trace?.budget ?? props.job?.budget)
const arbitration = computed(() => [...props.events].reverse().find(event => event.kind === 'arbiter_finished')?.payload
  ?? props.trace?.arbitration.runs.at(-1))
const roles = computed(() => critics.map(critic => {
  const latest = [...props.events].reverse().find(event => event.actor === critic.id &&
    (event.kind === 'critic_started' || event.kind === 'critic_finished'))
  const span = props.trace?.spans.filter(item => item.actor === critic.id && item.kind === 'critic').at(-1)
  const current = (latest?.started_at ?? 0) >= (span?.started_at ?? 0) ? latest : undefined
  const state = current ? (current.kind === 'critic_started' ? 'running' : current.payload?.outcome) : span?.outcome
  const payload = current?.payload ?? span?.payload
  return { ...critic, state, payload, elapsed: current?.duration_ms ?? span?.duration_ms }
}))
const resumable = computed(() => props.job && ['paused', 'recoverable_error', 'cleanup_error'].includes(props.job.status))
const canStop = computed(() => props.job && !terminal.has(props.job.status) &&
  !['cleanup_pending', 'cleanup_error'].includes(props.job.status))
const canPause = computed(() => props.job && ['queued', 'running'].includes(props.job.status))
</script>

<template>
  <aside class="monitor" aria-label="执行监控">
    <div class="monitor-header"><div><h2>执行监控</h2><p v-if="job">{{ statusLabel[job.status] }} · {{ stageLabel[job.stage] }}</p>
      <p v-else>选择任务后查看实时进度</p></div>
      <span :class="['connection', connection]"><i></i>{{ connectionLabel[connection] }}</span></div>

    <template v-if="job">
      <ol class="steps" aria-label="五阶段进度">
        <li v-for="step in steps" :key="step.label" :class="{
          current: selectedStage && step.stages.includes(selectedStage) && !terminal.has(job.status),
          seen: step.stages.some(stage => stagesSeen.has(stage)),
        }"><i></i>{{ step.label }}</li>
      </ol>
      <p v-if="job.error || job.notice" :class="job.error ? 'error compact' : 'muted compact'">{{ job.error || job.notice }}</p>
      <p v-if="job.scene_progress && job.stage === 'write'" class="muted compact">第 {{ job.scene_progress.chapter }} 章 · 场景 {{ job.scene_progress.done }} / {{ job.scene_progress.total }}</p>
      <div v-if="canPause || resumable || canStop" class="actions control">
        <button v-if="canPause" :disabled="pending || !!job.control" @click="emit('control', job, 'pause')">暂停</button>
        <button v-if="resumable" :disabled="pending" @click="emit('control', job, 'resume')">恢复任务</button>
        <button v-if="canStop" class="danger" :disabled="pending || job.control === 'cancel'" @click="emit('control', job, 'cancel')">
          {{ job.control === 'cancel' ? '正在停止' : '停止任务' }}</button>
      </div>
      <div class="budget" aria-label="任务预算">
        <div><span>请求数</span><strong>{{ numeral(budget?.calls) }}</strong></div>
        <div><span>Token · 含预留</span><strong>{{ numeral(budget?.tokens) }}</strong></div>
        <div><span>估算 ¥ · 含预留</span><strong>{{ budget?.cost_known ? budget.cost.toFixed(3) : '—' }}</strong></div>
      </div>
      <section v-if="job.review_mode === 'committee' && job.kind !== 'compliance' || roles.some(role => role.state)" class="block">
        <div class="block-title"><h3>审稿委员会</h3><small>三路并行</small></div>
        <div v-for="role in roles" :key="role.id" :class="['role-card', role.tone, { executing: role.state === 'running' }]">
          <div><strong>{{ role.name }}</strong><span>{{ role.state === 'ok' ? '已结束' : role.state === 'error' ? '执行失败'
            : role.state === 'running' ? '审查中' : '未开始' }}</span></div>
          <p v-if="role.payload?.error" class="error">{{ role.payload.error }}</p>
          <p v-else-if="role.state === 'ok'"><span>{{ numeral(role.payload?.total_tokens) }} tok</span> · {{ duration(role.elapsed) }}</p>
          <p v-else-if="role.state === 'running'" class="muted">等待审查结果</p>
        </div>
      </section>
      <section class="block">
        <div class="block-title"><h3>工具调用</h3><small>{{ trace?.tool_calls.length ?? 0 }} 次</small></div>
        <ToolLog :tools="trace?.tool_calls.slice(-6).reverse() ?? []" />
      </section>
      <section v-if="arbitration" class="block">
        <div class="block-title"><h3>主编仲裁</h3><small>已收敛</small></div>
        <p>锚点过滤 {{ arbitration.dropped_unanchored_count ?? 0 }} · 冲突裁决 {{ arbitration.conflict_resolution_count ?? 0 }} ·
          正式意见 {{ arbitration.issues ?? 0 }}</p>
      </section>
      <button class="trace-link" @click="emit('trace')">查看完整执行 Trace <span aria-hidden="true">↗</span></button>
      <small v-if="connection === 'closed' && activeStream.has(job.status)" class="muted">正在同步最新任务状态</small>
    </template>
    <div v-else class="monitor-empty">
      <ol class="steps" aria-label="五阶段进度"><li v-for="step in steps" :key="step.label"><i></i>{{ step.label }}</li></ol>
      <p class="muted">运行新任务后，这里会显示阶段推进、审稿角色和工具调用。</p>
    </div>
  </aside>
</template>

<style scoped>
.monitor{padding:19px 16px;min-width:0;position:sticky;top:0;height:100dvh;overflow:auto;border-left:1px solid var(--line);background:#f9f8f2}
.monitor-header,.block-title{display:flex;justify-content:space-between;align-items:flex-start;gap:8px}
.monitor-header h2{font:700 20px var(--serif);margin:0}.monitor-header p{color:var(--muted);font-size:12px;margin:4px 0 0}
.connection{font:10px var(--mono);display:inline-flex;align-items:center;gap:5px;color:var(--muted);white-space:nowrap;border:1px solid var(--line);border-radius:20px;padding:4px 6px}
.connection i{border-radius:50%;width:5px;height:5px;background:#a1a59a}.connection.live{color:var(--green)}.connection.live i{background:#629367;box-shadow:0 0 0 2px #d8e7d5}
.steps{list-style:none;padding:0;margin:20px 0 13px;display:grid;grid-template-columns:repeat(5,1fr)}
.steps li{font-size:11px;text-align:center;color:var(--muted);position:relative;display:grid;gap:5px;justify-items:center}
.steps li:not(:last-child)::after{content:'';height:1px;position:absolute;width:100%;left:50%;top:4px;background:var(--line-strong)}
.steps i{width:9px;height:9px;border:1px solid var(--line-strong);border-radius:50%;background:var(--paper);z-index:1}
.steps .current,.steps .seen{color:var(--pine)}.steps .current i,.steps .seen i{background:#5c785f;border-color:#5c785f}
.steps .current i{outline:3px solid #d4e3cc}.steps .current{font-weight:700}
.budget{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));border-block:1px solid var(--line);padding:10px 0;margin:13px 0 7px;gap:4px}
.budget div{display:grid;gap:4px}.budget span{font-size:10px;color:var(--muted)}.budget strong{font:600 15px var(--mono);overflow-wrap:anywhere}
.control{justify-content:flex-start}.control button{font-size:11px;padding:5px 8px}
.compact,.block p,.monitor-empty p{font-size:12px;margin:7px 0}
.block{padding:11px 0 6px;border-bottom:1px solid var(--line)}
.block h3{font-size:13px;margin:0 0 7px}.block small{color:var(--muted);font-size:11px}
.role-card{border:1px solid var(--line);border-left:3px solid var(--role,var(--green));border-radius:6px;background:var(--paper);padding:7px 8px;margin-bottom:5px}
.role-card div{display:flex;justify-content:space-between;gap:5px;font-size:12px}.role-card div span{color:var(--muted);font-size:11px}.role-card.executing div span{color:var(--green);font-weight:700}.role-card p{font:11px var(--mono);margin:2px 0}
.trace-link{display:flex;width:100%;justify-content:space-between;margin-top:12px}
@media(max-width:1130px){.monitor{position:relative;height:auto;border-left:0;border-top:1px solid var(--line)}}
</style>

