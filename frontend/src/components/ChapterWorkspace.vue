<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import { countChars, numeral, paragraphs } from '../types/presentation'
import type { Anchor, BookView, Revision } from '../types/runtime'
import DialogShell from './DialogShell.vue'

const props = defineProps<{ view: BookView; revision: Revision | null; anchor: Anchor | null; edition: 'candidate' | 'accepted';
  pending: boolean; editable: boolean; error: string }>()
const emit = defineEmits<{ save: [number, number, string]; version: ['candidate' | 'accepted']; export: [] }>()
const number = ref<number>()
const edit = ref<{ version: number; number: number; text: string; original: string; revision: string } | null>(null)
const highlight = ref<HTMLElement | null>(null)
const chapter = computed(() => props.revision?.chapters.find(item => item.number === number.value))
const rows = computed(() => paragraphs(chapter.value?.text ?? ''))
const mode = computed(() => props.edition === 'accepted' && props.revision?.id === props.view.accepted?.id ? 'accepted' :
  props.revision?.id === props.view.candidate?.id ? 'candidate' :
  props.revision?.id === props.view.accepted?.id ? 'accepted' : 'history')
const impact = computed(() => props.revision?.id === props.view.candidate?.id &&
  ['author_edit', 'author_batch_edit'].includes(props.revision?.source ?? '') ? props.view.book.author_edit_plan : undefined)
const anchorUnresolved = computed(() => {
  const anchor = props.anchor
  return anchor && anchor.chapter === number.value && anchor.quote &&
    anchor.target !== 'title' && anchor.target !== 'lead' && !located.value.length
})
const chars = computed(() => props.revision?.chapters.reduce((total, row) => total + countChars(row.text), 0) ?? 0)

watch(() => [props.revision?.id, props.anchor] as const, async ([id, anchor]) => {
  const revision = props.revision
  if (anchor?.chapter && revision?.chapters.some(item => item.number === anchor.chapter)) number.value = anchor.chapter
  else if (!revision?.chapters.some(item => item.number === number.value)) number.value = revision?.chapters[0]?.number
  if (edit.value && edit.value.revision !== id) edit.value = null
  if (anchor) {
    await nextTick()
    highlight.value?.scrollIntoView({ block: 'center', behavior: 'smooth' })
  }
}, { immediate: true })

const located = computed(() => {
  const anchor = props.anchor
  if (!anchor || anchor.chapter !== number.value || anchor.target === 'title' || anchor.target === 'lead') return []
  const first = anchor.paragraph ? anchor.paragraph - 1 : undefined
  if (first !== undefined && rows.value[first] !== undefined) {
    const last = Math.min(rows.value.length - 1, (anchor.paragraph_end ?? anchor.paragraph ?? 1) - 1)
    const selected = rows.value.slice(first, last + 1)
    if (selected.join('\n').includes(anchor.quote) || selected.join('').includes(anchor.quote)) {
      return selected.map((_, index) => first + index)
    }
  }
  const exact = anchor.quote ? rows.value.findIndex(row => row.includes(anchor.quote)) : -1
  return exact >= 0 ? [exact] : []
})

function parts(text: string) {
  const quote = props.anchor?.quote
  const offset = quote ? text.indexOf(quote) : -1
  return offset < 0 ? null : [text.slice(0, offset), quote, text.slice(offset + (quote?.length ?? 0))]
}
function attachHighlight(element: unknown, index: number) {
  if (index === located.value[0]) highlight.value = element instanceof HTMLElement ? element : null
}
function startEdit() {
  if (!chapter.value || !props.revision) return
  edit.value = { version: props.view.book.version, number: chapter.value.number, text: chapter.value.text,
    original: chapter.value.text, revision: props.revision.id }
}
</script>

<template>
  <section class="surface chapter-workspace">
    <div class="paper-bar">
      <div class="versions" aria-label="正文版本">
        <button :class="{ selected: mode === 'candidate' }" :disabled="!view.candidate" @click="emit('version', 'candidate')">候选稿</button>
        <button :class="{ selected: mode === 'accepted' }" :disabled="!view.accepted" @click="emit('version', 'accepted')">正式稿</button>
        <span v-if="mode === 'history' && revision" class="pill">历史版本 {{ revision.id.slice(0, 8) }}</span>
      </div>
      <button :disabled="pending || !view.accepted" @click="emit('export')">导出投稿包 <span aria-hidden="true">↗</span></button>
    </div>
    <div v-if="revision" class="paper-body">
      <h2 :class="{ 'anchor-hit': anchor?.target === 'title' && revision.title.includes(anchor.quote) }">{{ revision.title || view.book.title }}</h2>
      <p v-if="revision.lead" class="lead" :class="{ 'anchor-hit': anchor?.target === 'lead' && revision.lead.includes(anchor.quote) }">{{ revision.lead }}</p>
      <p class="muted manuscript-meta">{{ revision.chapters.length }} / {{ view.book.brief.chapter_count }} 章 · {{ numeral(chars) }} 字</p>
      <section v-if="impact" class="warning impact">
        <strong>章节修改影响</strong>
        <p>已修改 {{ impact.changed_chapters.join('、') || '—' }} · 依赖章节 {{ impact.dependent_chapters.join('、') || '—' }}
          · 待承接复核 {{ impact.review_chapters.join('、') || '—' }}</p>
        <small>{{ impact.reason }}</small>
      </section>
      <section v-else-if="revision.impacts?.length" class="warning impact">
        <strong>章节修改影响</strong>
        <p v-for="item in revision.impacts" :key="item.chapter">第 {{ item.chapter }} 章待复核，前文第 {{ item.changed_chapters.join('、') }} 章已修改。</p>
      </section>
      <div v-if="chapter" class="chapter-tools">
        <label>章节<select v-model="number">
          <option v-for="item in revision.chapters" :key="item.number" :value="item.number">第 {{ item.number }} 章</option>
        </select></label>
        <div class="actions"><small class="muted">{{ chapter.complete ? '完整章节' : '写作中' }}</small>
          <button :disabled="pending || !editable || mode !== 'candidate'" @click="startEdit">编辑本章</button></div>
      </div>
      <p v-if="anchorUnresolved" class="warning">当前稿件中未找到该引文。请检查意见对应的版本。</p>
      <article v-if="chapter" class="manuscript" :aria-label="'第 ' + chapter.number + ' 章正文'">
        <p v-for="(row, index) in rows" :key="index" :ref="element => attachHighlight(element, index)"
          :class="{ 'anchor-hit': located.includes(index) }"
          :id="'chapter-' + chapter.number + '-paragraph-' + (index + 1)">
          <template v-if="located.includes(index) && parts(row)">{{ parts(row)?.[0] }}<mark>{{ parts(row)?.[1] }}</mark>{{ parts(row)?.[2] }}</template>
          <template v-else>{{ row }}</template>
        </p>
      </article>
    </div>
    <div v-else class="empty-workspace">
      <div class="empty-icon" aria-hidden="true"><i></i><i></i><i></i></div>
      <h2>正文尚未生成</h2>
      <p class="muted">完成大纲确认后，后台会逐章写作。</p>
    </div>
  </section>
  <DialogShell v-if="edit" :title="'编辑第 ' + edit.number + ' 章'" :locked="pending" @close="edit = null">
    <form class="form" @submit.prevent="emit('save', edit.version, edit.number, edit.text)">
      <label>本章正文<textarea v-model="edit.text" maxlength="100000" rows="14" required /></label>
      <p class="muted">保存会更新候选稿。当前正式稿仍可从版本栏打开。</p>
      <p v-if="error" class="error" role="alert">{{ error }}</p>
      <div class="actions"><button type="button" :disabled="pending" @click="edit = null">取消</button>
        <button class="primary" :disabled="pending || !edit.text.trim() || edit.text === edit.original">保存章节</button></div>
    </form>
  </DialogShell>
</template>

<style scoped>
.chapter-workspace{overflow:hidden}.paper-bar{padding:11px 16px;border-bottom:1px solid var(--line);display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap}
.versions{display:flex;gap:4px;align-items:center}.versions button{background:transparent;border-color:transparent}.versions button.selected{background:var(--soft);color:var(--pine);font-weight:700}
.paper-body{max-width:810px;margin:auto;padding:24px clamp(16px,4vw,46px) 45px}.paper-body h2,.empty-workspace h2{font:700 26px var(--serif);margin:0 0 10px}
.lead{font-family:var(--serif);white-space:pre-wrap}.manuscript-meta{font:12px var(--mono);margin:0 0 20px}
.chapter-tools{border-block:1px solid var(--line);padding:8px 0;display:flex;justify-content:space-between;align-items:center;gap:8px}.chapter-tools label{display:flex;align-items:center;gap:8px}
.chapter-tools select{width:auto}.manuscript{font:17px/1.95 var(--serif)}.manuscript p{margin:16px 0;white-space:pre-wrap;overflow-wrap:anywhere}
.anchor-hit{background:#f7e9bf;border-radius:3px;box-shadow:-5px 0 #b48b3e}.anchor-hit mark{background:#efcc73;color:var(--ink)}
.impact{margin-bottom:15px}.impact p{margin:5px 0}.empty-workspace{text-align:center;display:grid;justify-items:center;align-content:center;min-height:340px;padding:26px}
.empty-workspace h2{margin:17px 0 0}.empty-icon{width:48px;height:55px;border:1px solid var(--line-strong);border-radius:7px;padding:13px 10px;display:grid;gap:4px;transform:rotate(-7deg);background:#f7f3e8}
.empty-icon i{width:100%;height:1px;background:#a09d8b}.empty-icon i:last-child{width:70%}
</style>

