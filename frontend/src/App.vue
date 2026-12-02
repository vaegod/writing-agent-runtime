<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import { api } from './api/client'
import { useWorkbench } from './composables/useWorkbench'
import { useJobEvents } from './composables/useJobEvents'
import { busy, statusLabel } from './types/presentation'
import type { Anchor, Brief, Committee, ControlAction, Job, JobKind, Plan, ReviewMode, Revision } from './types/runtime'
import BookSidebar from './components/BookSidebar.vue'
import BookForm from './components/BookForm.vue'
import TaskActions from './components/TaskActions.vue'
import ChapterWorkspace from './components/ChapterWorkspace.vue'
import OutlinePanel from './components/OutlinePanel.vue'
import LiveMonitor from './components/LiveMonitor.vue'
import ReviewPanel from './components/ReviewPanel.vue'
import RevisionCompare from './components/RevisionCompare.vue'
import TraceWaterfall from './components/TraceWaterfall.vue'
import DialogShell from './components/DialogShell.vue'

const {
  books, bookId, view, job, activeJob, health, mode, loading, pending, error, notice,
  selectBook, selectJob, setMode, refresh, queueRefresh, run, reportError,
} = useWorkbench()
const { events, trace, traceError, connection, refreshTrace } = useJobEvents(job, queueRefresh)
const tabs = [
  { id: 'manuscript', name: '章节正文' }, { id: 'outline', name: '大纲' },
  { id: 'review', name: '审稿与采纳' }, { id: 'compare', name: '稿件对照' },
  { id: 'trace', name: '执行 Trace' },
] as const
const tab = ref<(typeof tabs)[number]['id']>('manuscript')
const createOpen = ref(false)
const adoptDraft = ref<{ book: string; revision: string; version: number; reviewed: boolean; reason: string } | null>(null)
const edition = ref<'candidate' | 'accepted'>('candidate')
const history = ref<Revision | null>(null)
const anchor = ref<Anchor | null>(null)
const taskForm = ref<HTMLElement | null>(null)
let jobIntent: { signature: string; key: string } | undefined
let locating: AbortController | undefined

const revision = computed(() => history.value ?? (edition.value === 'accepted'
  ? view.value?.accepted ?? view.value?.candidate : view.value?.candidate ?? view.value?.accepted) ?? null)
const editable = computed(() => !activeJob.value || !busy.has(activeJob.value.status))
const canAdopt = computed(() => Boolean(view.value?.candidate?.complete &&
  view.value.candidate.id !== view.value.accepted?.id && !activeJob.value))
const canRevise = computed(() => Boolean(revision.value?.chapters.length && !activeJob.value))
const committee = computed<Committee | undefined>(() => {
  const recorded = view.value?.book.quality_report?.committee
  if (recorded) return recorded
  return job.value?.quality_report?.committee ?? [...events.value].reverse()
    .find((item): item is typeof item & Committee => item.kind === 'review_committee'
      && typeof item.revision === 'string' && Array.isArray(item.advisory_notes))
})

watch(bookId, () => {
  locating?.abort()
  history.value = null
  anchor.value = null
  edition.value = 'candidate'
  tab.value = 'manuscript'
})
watch(() => [activeJob.value?.id, activeJob.value?.status] as const, ([id, status], previous) => {
  if (id && status === 'waiting_author' && activeJob.value?.stage === 'approve' &&
      (previous?.[0] !== id || previous[1] !== status)) tab.value = 'outline'
})

function openCreate() {
  error.value = ''
  createOpen.value = true
}
function createBook(title: string, brief: Brief, reviewMode: ReviewMode) {
  return run(async () => {
    const book = await api.createBook(title, brief)
    setMode(reviewMode)
    books.value = [...books.value, book]
    createOpen.value = false
    await selectBook(book.id)
    notice.value = '作品已创建，可以发起大纲规划。'
  })
}
function start(kind: JobKind, instruction: string, chapters: number[] | null) {
  return run(async () => {
    const current = view.value
    if (!current) return
    const local = kind === 'revise' && Boolean(chapters?.length)
    const body = { expected_version: current.book.version, kind, instruction, chapter_scope: chapters,
      review_mode: mode.value, review_scope: local ? 'local' : 'full',
      workflow: kind === 'revise' && !local && (current.candidate ?? current.accepted)?.complete
        ? 'review_revise_accept' : 'standard' } as const
    const signature = JSON.stringify([current.book.id, body])
    if (jobIntent?.signature !== signature) jobIntent = { signature, key: crypto.randomUUID() }
    const created = await api.createJob(current.book.id, { ...body, idempotency_key: jobIntent.key })
    jobIntent = undefined
    selectJob(created)
    await refresh(true)
    notice.value = '任务已加入队列。'
  })
}
function control(item: Job, action: ControlAction) {
  if (action === 'cancel' && !window.confirm('停止此任务？已经保存的章节会保留。')) return
  return run(async () => {
    await api.control(item.id, action)
    await refresh(true)
  })
}
function approve(id: string, version: number, plan?: Plan) {
  return run(async () => {
    await api.approve(id, version, plan)
    await refresh(true)
    tab.value = 'manuscript'
    notice.value = '大纲已确认，后台将继续写作。'
  })
}
function saveChapter(version: number, number: number, text: string) {
  return run(async () => {
    if (!view.value) return
    await api.saveChapter(view.value.book.id, version, number, text)
    switchEdition('candidate')
    await refresh(true)
    notice.value = '章节已保存到候选稿。'
  })
}
function switchEdition(next: 'candidate' | 'accepted') {
  locating?.abort()
  edition.value = next
  history.value = null
  anchor.value = null
}
async function locate(item: Anchor) {
  const current = view.value
  if (!current) return
  locating?.abort()
  const controller = new AbortController()
  locating = controller
  error.value = ''
  try {
    let source: Revision | null = null
    if (item.revision && item.revision !== current.candidate?.id && item.revision !== current.accepted?.id) {
      source = await api.version(current.book.id, item.revision, controller.signal)
    }
    if (controller.signal.aborted || bookId.value !== current.book.id) return
    edition.value = item.revision && item.revision === current.accepted?.id ? 'accepted' : 'candidate'
    history.value = source
    anchor.value = { ...item }
    tab.value = 'manuscript'
  } catch (cause) {
    if (!controller.signal.aborted) reportError(cause)
  }
}
function openAdopt() {
  const current = view.value
  if (!current?.candidate || !canAdopt.value) return
  error.value = ''
  adoptDraft.value = { book: current.book.id, revision: current.candidate.id, version: current.book.version,
    reviewed: current.acceptance.state === 'passed', reason: '' }
}
function adopt() {
  return run(async () => {
    const draft = adoptDraft.value
    if (!draft || (!draft.reviewed && !draft.reason.trim())) return
    await api.adopt(draft.book, draft.revision, draft.version, draft.reviewed ? undefined : draft.reason.trim())
    adoptDraft.value = null
    await refresh(true)
    notice.value = draft.reviewed ? '已采纳为正式稿。' : '已记录作者带意见采纳。'
  })
}
function exportBook() {
  return run(async () => {
    if (!view.value) return
    const { path, text } = await api.export(view.value.book.id, view.value.book.version)
    const url = URL.createObjectURL(new Blob([text], { type: 'text/markdown;charset=utf-8' }))
    const download = document.createElement('a')
    download.href = url
    download.download = '投稿包.md'
    download.click()
    setTimeout(() => URL.revokeObjectURL(url), 1000)
    notice.value = '投稿包已写入 ' + path
  })
}
async function configureRevision() {
  await nextTick()
  const details = taskForm.value?.querySelector('details')
  if (details) details.open = true
  taskForm.value?.scrollIntoView({ block: 'center', behavior: 'smooth' })
  details?.querySelector('textarea')?.focus({ preventScroll: true })
}
</script>

<template>
  <div class="layout">
    <BookSidebar :books="books" :book-id="bookId" :jobs="view?.jobs ?? []" :job-id="job?.id" :health="health"
      @create="openCreate" @book="selectBook" @job="selectJob" />
    <main id="main" class="main">
      <header class="hero">
        <div class="crumb">作者工作台 <span aria-hidden="true">/</span> {{ view ? '作品详情' : '作品库' }}</div>
        <div class="hero-title"><h1>{{ view?.book.title ?? '作品库' }}</h1>
          <span v-if="activeJob" class="pill"><i></i>{{ statusLabel[activeJob.status] }}</span></div>
        <p v-if="view">{{ view.book.brief.genre ? view.book.brief.genre + ' · ' : '' }}{{ view.book.brief.pov ?? '叙述视角待定' }}
          · {{ (view.candidate ?? view.accepted)?.chapters.length ?? 0 }} / {{ view.book.brief.chapter_count }} 章</p>
      </header>
      <p v-if="error && !createOpen && !adoptDraft" class="error banner" role="alert">{{ error }}</p>
      <p v-if="notice" class="notice banner" role="status">{{ notice }}</p>
      <template v-if="view">
        <div ref="taskForm"><TaskActions :key="view.book.id" :view="view" :mode="mode" :active="activeJob" :pending="pending"
          @mode="setMode" @start="start" /></div>
        <nav class="main-tabs" aria-label="作品工作区">
          <button v-for="item in tabs" :key="item.id" :aria-pressed="tab === item.id" @click="tab = item.id">{{ item.name }}</button>
        </nav>
        <ChapterWorkspace v-if="tab === 'manuscript'" :view="view" :revision="revision" :edition="edition" :anchor="anchor" :pending="pending"
          :editable="editable" :error="error" @save="saveChapter" @version="switchEdition" @export="exportBook" />
        <OutlinePanel v-else-if="tab === 'outline'" :view="view" :active="activeJob" :pending="pending"
          :error="error" @approve="approve" />
        <ReviewPanel v-else-if="tab === 'review'" :view="view" :committee="committee" :pending="pending" :can-adopt="canAdopt"
          :can-revise="canRevise" @locate="locate" @revise="configureRevision" @compare="tab = 'compare'" @adopt="openAdopt" />
        <RevisionCompare v-else-if="tab === 'compare'" :view="view" />
        <TraceWaterfall v-else :job="job" :trace="trace" :error="traceError" @refresh="refreshTrace" />
      </template>
      <div v-else class="surface landing">
        <div class="paper-emblem" aria-hidden="true"><i></i><i></i><i></i></div>
        <template v-if="loading"><h2>正在读取作品</h2></template>
        <template v-else>
          <h2>从一个故事开始</h2>
          <p class="muted">新建作品后，即可规划大纲、浏览章节、处理审稿意见。</p>
          <button class="primary" @click="openCreate">新建作品 <span aria-hidden="true">→</span></button>
        </template>
      </div>
    </main>
    <LiveMonitor :job="job" :events="events" :trace="trace" :connection="connection" :pending="pending"
      @control="control" @trace="tab = 'trace'" />
  </div>
  <BookForm v-if="createOpen" :pending="pending" :error="error" :mode="mode" @close="createOpen = false" @save="createBook" />
  <DialogShell v-if="adoptDraft" :title="adoptDraft.reviewed ? '确认采纳正式稿' : '作者带意见采纳'"
    :locked="pending" @close="adoptDraft = null">
    <form class="form" @submit.prevent="adopt">
      <p v-if="adoptDraft.reviewed">当前候选稿已完成有效整稿验收。确认后将设为正式稿。</p>
      <template v-else><p>当前候选稿尚未完成有效整稿验收。系统会保留验收结论并记录你的采纳原因。</p>
        <label>采纳原因<textarea v-model="adoptDraft.reason" required maxlength="4000" rows="4" /></label></template>
      <p v-if="error" class="error" role="alert">{{ error }}</p>
      <div class="actions"><button type="button" :disabled="pending" @click="adoptDraft = null">取消</button>
        <button class="primary" :disabled="pending || (!adoptDraft.reviewed && !adoptDraft.reason.trim())">确认采纳</button></div>
    </form>
  </DialogShell>
</template>

<style scoped>
.layout { display:grid; grid-template-columns:220px minmax(0,1fr) 318px; min-height:100dvh; }
.main { min-width:0; width:100%; max-width:1120px; margin:0 auto; padding:27px clamp(20px,3vw,46px) 42px; }
.hero { position:relative; border-bottom:1px solid var(--line); padding:0 0 17px; margin-bottom:18px; }
.crumb { color:var(--muted); font-size:12px; display:flex; gap:9px; align-items:center; }
.crumb span { color:#9a9d86; }.hero-title { display:flex; align-items:center; flex-wrap:wrap; gap:12px; margin-top:10px; }
.hero h1 { font:700 clamp(25px,3vw,37px)/1.3 var(--serif); letter-spacing:.025em; margin:0; overflow-wrap:anywhere; }
.hero p { margin:6px 0 0; color:var(--muted); font-size:13px; }
.hero-title i { width:6px; height:6px; border-radius:50%; background:#688a63; }
.main-tabs { display:flex; gap:15px; margin-bottom:16px; padding:0 0 2px; overflow:auto; border-bottom:1px solid var(--line); }
.main-tabs button { border:0; border-radius:0; border-bottom:2px solid transparent; background:transparent; color:var(--muted); white-space:nowrap; padding:8px 4px; }
.main-tabs button[aria-pressed="true"] { border-bottom-color:var(--pine); color:var(--ink); font-weight:700; }
.landing { min-height:400px; display:grid; justify-items:center; align-content:center; text-align:center; padding:26px; }
.landing h2 { font:700 26px var(--serif); margin:18px 0 2px; }.landing p { margin:8px 0 18px; }
.paper-emblem { display:grid; gap:7px; width:62px; height:71px; border:1px solid var(--line-strong); border-radius:9px;
  background:#f2eedf; padding:16px 12px; transform:rotate(-8deg); box-shadow:6px 5px 0 #e9eddf; }
.paper-emblem i { background:#8b937a; height:1px; }.paper-emblem i:last-child { width:66%; }
.banner { margin:0 0 12px; padding:9px 12px; border-radius:7px; overflow-wrap:anywhere; }.notice { background:var(--soft); color:var(--pine); }
@media(max-width:1130px) { .layout { grid-template-columns:195px minmax(0,1fr); }.layout > :last-child { grid-column:2; } }
@media(max-width:940px) { .layout { grid-template-columns:minmax(0,1fr); }.layout > :last-child { grid-column:1; }.main { padding:18px 16px 28px; } }
</style>

