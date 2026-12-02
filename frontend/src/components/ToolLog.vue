<script setup lang="ts">
import { duration, timeLabel } from '../types/presentation'
import type { TraceSpan } from '../types/runtime'

defineProps<{ tools: TraceSpan[] }>()
</script>

<template>
  <p v-if="!tools.length" class="muted">暂无只读工具调用。</p>
  <div v-for="tool in tools" :key="tool.span_id" class="tool">
    <details>
      <summary>
        <span class="tool-name">{{ tool.payload.tool_name ?? '工具' }}</span>
        <span class="metric">{{ duration(tool.duration_ms) }}</span>
      </summary>
      <p class="muted">{{ timeLabel(tool.started_at) }} · {{ ({ ok: '已返回', blocked: '已拦截', error: '失败', running: '进行中' } as Record<string, string>)[tool.outcome] ?? tool.outcome }}</p>
      <pre v-if="tool.payload.arguments">{{ JSON.stringify(tool.payload.arguments, null, 2) }}</pre>
      <p v-if="tool.payload.result?.characters !== undefined" class="muted">返回 {{ tool.payload.result.characters }} 字{{ tool.payload.result.truncated ? ' · 已截断' : '' }}</p>
      <p v-if="tool.payload.result?.states !== undefined" class="muted">状态 {{ tool.payload.result.states }} · 关系 {{ tool.payload.result.relations }}</p>
      <blockquote v-for="(source, index) in tool.payload.result?.sources" :key="index">
        <small>第 {{ source.chapter }} 章 · 第 {{ source.paragraph }} 段</small>{{ source.quote }}
      </blockquote>
    </details>
  </div>
</template>

<style scoped>
.tool{padding:8px 0;border-bottom:1px solid var(--line);font-size:12px}.tool:last-child{border-bottom:0}
summary{display:flex;justify-content:space-between;align-items:baseline;gap:8px}
summary::before{content:'+';color:var(--green);font-weight:700}details[open] summary::before{content:'−'}
.tool-name{flex:1;font:11px var(--mono);overflow-wrap:anywhere}.tool p{margin:6px 0}pre{margin:4px 0;white-space:pre-wrap;overflow-wrap:anywhere}
blockquote{color:var(--muted);margin:7px 0 0;padding-left:8px;border-left:2px solid var(--line-strong);overflow-wrap:anywhere}
blockquote small{display:block;color:var(--ink)}
</style>

