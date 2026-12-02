<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { api } from '../api/client'
import type { BookView, Revision } from '../types/runtime'

const props = defineProps<{ view: BookView }>()
const baseline = ref<'parent' | 'accepted'>('parent')
const before = ref<Revision | null>(null)
const loading = ref(false)
const error = ref('')
const chosen = ref<number>()
const sourceId = computed(() => baseline.value === 'accepted' ? props.view.accepted?.id : props.view.candidate?.parent)

watch(() => [props.view.book.id, sourceId.value, props.view.accepted?.id] as const, async ([book, source], _, cleanup) => {
  const controller = new AbortController()
  cleanup(() => controller.abort())
  before.value = null
  error.value = ''
  loading.value = false
  if (!source) return
  if (source === props.view.accepted?.id) {
    before.value = props.view.accepted
    return
  }
  loading.value = true
  try {
    before.value = await api.version(book, source, controller.signal)
  } catch (cause) {
    if (!controller.signal.aborted) error.value = String(cause instanceof Error ? cause.message : cause)
  } finally {
    if (!controller.signal.aborted) loading.value = false
  }
}, { immediate: true })

const chapters = computed(() => [...new Set([
  ...(before.value?.chapters.map(item => item.number) ?? []),
  ...(props.view.candidate?.chapters.map(item => item.number) ?? []),
])].sort((a, b) => a - b))
const beforeText = (number: number) => before.value?.chapters.find(item => item.number === number)?.text
const afterText = (number: number) => props.view.candidate?.chapters.find(item => item.number === number)?.text
const changed = computed(() => chapters.value.filter(number => beforeText(number) !== afterText(number)))
watch([chapters, changed, sourceId], () => {
  if (chosen.value === undefined || !chapters.value.includes(chosen.value)) chosen.value = changed.value[0] ?? chapters.value[0]
}, { immediate: true })
</script>

<template>
  <section class="surface compare">
    <div class="section-title"><h2>稿件对照</h2><span v-if="before" class="pill">{{ changed.length }} 章有变化</span></div>
    <div class="selectors">
      <label>对照基准<select v-model="baseline">
        <option value="parent">候选稿的上一版本</option><option value="accepted">已采纳正式稿</option>
      </select></label>
      <label v-if="chapters.length">章节<select v-model="chosen">
        <option v-for="number in chapters" :key="number" :value="number">第 {{ number }} 章{{ changed.includes(number) ? ' · 有变化' : '' }}</option>
      </select></label>
    </div>
    <p v-if="error" class="error" role="alert">{{ error }}</p>
    <p v-else-if="loading" class="muted">正在读取历史稿件…</p>
    <p v-else-if="!sourceId" class="muted">该对照基准暂无正文。</p>
    <template v-else-if="before && view.candidate">
      <div class="columns">
        <article><h3>修改前 <small>{{ before.id.slice(0, 8) }}</small></h3><strong>{{ before.title }}</strong>
          <pre v-if="chosen !== undefined">{{ beforeText(chosen) ?? '该版本没有此章。' }}</pre></article>
        <article><h3>当前候选 <small>{{ view.candidate.id.slice(0, 8) }}</small></h3><strong>{{ view.candidate.title }}</strong>
          <pre v-if="chosen !== undefined">{{ afterText(chosen) ?? '该版本没有此章。' }}</pre></article>
      </div>
    </template>
  </section>
</template>

<style scoped>
.compare{padding:24px}.selectors{display:flex;gap:12px;flex-wrap:wrap;margin:15px 0}.selectors select{margin-top:4px}
.columns{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:1px;background:var(--line);border:1px solid var(--line);border-radius:9px;overflow:hidden}
article{padding:13px;background:var(--surface);min-width:0}h3{margin:0 0 10px;font-size:14px}small{color:var(--muted);font:11px var(--mono)}
pre{white-space:pre-wrap;overflow-wrap:anywhere;font:14px/1.75 var(--serif);margin:12px 0 0}
@media(max-width:560px){.columns{grid-template-columns:1fr}}
</style>

