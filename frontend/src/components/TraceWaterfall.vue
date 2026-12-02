<script setup lang="ts">
import { computed, ref } from 'vue'
import { actorLabel, critics, duration, numeral, stageLabel, timeLabel } from '../types/presentation'
import type { Job, JobTrace, TraceSpan } from '../types/runtime'
import ToolLog from './ToolLog.vue'

const props = defineProps<{ job: Job | null; trace: JobTrace | null; error: string }>()
const emit = defineEmits<{ refresh: [] }>()
const allSpans = ref(false)
const visible = computed(() => props.trace?.spans.filter(span => allSpans.value || span.kind !== 'model') ?? [])
const bounds = computed(() => {
  const spans = props.trace?.spans ?? []
  const start = spans[0]?.started_at ?? 0
  const finish = spans.reduce((end, span) => Math.max(end, span.ended_at ?? span.started_at), start)
  return { start, width: Math.max((finish - start) * 1000, 1) }
})
const ticks = computed(() => [0, .25, .5, .75, 1].map(part => duration(bounds.value.width * part)))
const tokens = computed(() => critics.map(critic => {
  const receipts = props.trace?.spans.filter(span => span.kind === 'model'
    && span.actor === critic.id && span.payload.usage?.total_tokens != null) ?? []
  const sum = (key: 'prompt_tokens' | 'completion_tokens') =>
    receipts.length ? receipts.reduce((subtotal, span) => subtotal + (span.payload.usage?.[key] ?? 0), 0) : null
  return { ...critic, input: sum('prompt_tokens'), output: sum('completion_tokens') }
}))
const showMoney = computed(() => Boolean(props.trace?.budget.cost_known ||
  (props.trace?.usage.usage_priced_rmb ?? 0) > 0))
function bar(span: TraceSpan) {
  const width = bounds.value.width
  const elapsed = span.duration_ms ?? 0
  return { left: ((span.started_at - bounds.value.start) * 100000 / width) + '%',
    width: Math.min(elapsed * 100 / width, 100) + '%' }
}
function name(span: TraceSpan) {
  if (span.kind === 'stage') return stageLabel[span.stage]
  if (span.kind === 'tool') return span.payload.tool_name ?? '工具调用'
  if (span.kind === 'model') return actorLabel(span.actor) + ' · 模型请求'
  return actorLabel(span.actor)
}
</script>

<template>
  <section class="surface waterfall">
    <div class="section-title"><h2>执行 Trace</h2><button :disabled="!job" @click="emit('refresh')">刷新</button></div>
    <p v-if="error" class="error" role="alert">{{ error }}</p>
    <p v-else-if="!trace" class="muted">{{ job ? '正在读取执行记录…' : '请选择一个任务。' }}</p>
    <template v-else>
      <div class="trace-stats">
        <div><span>并行重叠</span><strong>{{ duration(trace.parallel.overlap_ms) }}</strong></div>
        <div><span>峰值并发</span><strong>{{ trace.parallel.max_concurrency }}</strong></div>
        <div><span>已返回 Token</span><strong>{{ trace.usage.usage_calls ? numeral(trace.usage.total_tokens) : '—' }}</strong></div>
        <div><span>按用量估算</span><strong>{{ showMoney ? '¥' + trace.usage.usage_priced_rmb.toFixed(4) : '—' }}</strong></div>
      </div>
      <p class="trace-note muted">角色运行窗口 {{ duration(trace.parallel.occupied_ms) }} · 已知用量请求
        {{ trace.usage.usage_calls }} / {{ trace.usage.requests }} · 未结算预留 ¥{{ trace.usage.reserved_rmb.toFixed(4) }}</p>
      <label class="toggle"><input v-model="allSpans" type="checkbox" /> 包含模型请求</label>
      <div v-if="visible.length" class="timeline" aria-label="执行耗时瀑布图">
        <div class="row scale" aria-hidden="true"><span>阶段 / 执行角色</span><div><span v-for="(tick, i) in ticks" :key="i">{{ tick }}</span></div><span>耗时</span></div>
        <div v-for="span in visible" :key="span.span_id" class="row"
          :title="timeLabel(span.started_at) + ' → ' + (span.ended_at ? timeLabel(span.ended_at) : '进行中')">
          <span class="span-label" :class="{ nested: span.parent_span_id }">{{ name(span) }}</span>
          <div class="rail"><i :class="[critics.find(role => role.id === span.actor)?.tone, span.kind,
            { unfinished: span.ended_at == null }]" :style="bar(span)"></i></div>
          <span class="metric">{{ duration(span.duration_ms) }}</span>
        </div>
      </div>
      <p v-else class="muted">此任务暂无已记录的节点 Span。</p>
      <section v-if="trace.parallel.critic_spans || tokens.some(role => role.input !== null)" class="trace-detail">
        <h3>角色 Token</h3>
        <table><thead><tr><th>角色</th><th>输入</th><th>输出</th></tr></thead>
          <tbody><tr v-for="role in tokens" :key="role.id"><th><span :class="['pill', role.tone]">{{ role.name }}</span></th>
            <td>{{ numeral(role.input) }}</td><td>{{ numeral(role.output) }}</td></tr></tbody></table>
      </section>
      <section class="trace-detail">
        <h3>只读工具明细</h3><ToolLog :tools="trace.tool_calls" />
        <p v-if="trace.arbitration.runs.length" class="muted">锚点过滤 {{ trace.arbitration.dropped_unanchored_count }} ·
          证据过滤 {{ trace.arbitration.dropped_unanchored_evidence_count }} · 冲突裁决 {{ trace.arbitration.conflict_resolution_count }}</p>
      </section>
    </template>
  </section>
</template>

<style scoped>
.waterfall{padding:23px}
.trace-stats{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:1px;background:var(--line);border:1px solid var(--line);border-radius:8px;overflow:hidden;margin:16px 0 8px}
.trace-stats div{background:var(--surface);padding:10px;min-width:0}.trace-stats span{display:block;color:var(--muted);font-size:11px}.trace-stats strong{font:600 17px var(--mono);overflow-wrap:anywhere}
.trace-note{font-size:12px}.toggle{display:flex;gap:6px;align-items:center;font-size:12px}.toggle input{width:auto}
.timeline{overflow:auto;margin:15px 0;border-block:1px solid var(--line)}.row{min-width:398px;display:grid;grid-template-columns:minmax(95px,1fr) 3fr 64px;gap:8px;align-items:center;min-height:29px;border-bottom:1px solid var(--line);font-size:12px;padding:0 4px}
.row:last-child{border-bottom:0}.scale{color:var(--muted);font:10px var(--mono)}.scale>div{display:flex;justify-content:space-between}
.span-label{overflow-wrap:anywhere}.nested{padding-left:6px;border-left:1px solid var(--line-strong)}
.rail{position:relative;height:19px;background:repeating-linear-gradient(to right,#e8e9e0 0 1px,transparent 1px 25%);border-right:1px solid #e8e9e0}
.rail i{position:absolute;display:block;top:4px;height:11px;min-width:2px;border-radius:3px 1px 1px 3px;background:var(--role,#6c806e)}
.rail i.arbiter{background:#856742}.rail i.tool{top:7px;height:6px}.rail i.model{opacity:.5}.rail i.unfinished{min-width:5px;outline:1px dashed #86978e}
.trace-detail{margin-top:19px}.trace-detail h3{font-size:14px;margin:0 0 7px}.trace-detail p{font-size:12px}
table{width:100%;border-collapse:collapse}th,td{padding:6px;border-bottom:1px solid var(--line);font-size:12px;text-align:left}
td{font-family:var(--mono)}
@media(max-width:550px){.trace-stats{grid-template-columns:repeat(2,minmax(0,1fr))}.waterfall{padding:14px}}
</style>

