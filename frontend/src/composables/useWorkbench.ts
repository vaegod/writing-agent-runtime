import { computed, onMounted, onUnmounted, ref, shallowRef } from 'vue'
import { api } from '../api/client'
import { activeStream, terminal } from '../types/presentation'
import type { BookSummary, BookView, Health, Job, ReviewMode } from '../types/runtime'

export function useWorkbench() {
  const books = ref<BookSummary[]>([])
  const bookId = ref('')
  const view = shallowRef<BookView | null>(null)
  const health = shallowRef<Health | null>(null)
  const jobId = ref('')
  const mode = ref<ReviewMode>(localStorage.getItem('v3-review-mode') === 'committee' ? 'committee' : 'single')
  const loading = ref(true)
  const pending = ref(false)
  const error = ref('')
  const notice = ref('')
  let reading: AbortController | undefined
  let refreshTimer: ReturnType<typeof setTimeout> | undefined
  let refreshAgain = false
  let poll: ReturnType<typeof setInterval> | undefined
  const job = computed(() => view.value?.jobs.find(item => item.id === jobId.value) ?? null)
  const activeJob = computed(() => view.value?.jobs.find(item => !terminal.has(item.status)) ?? null)

  function setMode(next: ReviewMode) {
    mode.value = next
    localStorage.setItem('v3-review-mode', next)
  }

  function reportError(cause: unknown) {
    error.value = cause instanceof Error ? cause.message : String(cause)
  }

  function updateView(next: BookView) {
    view.value = next
    books.value = books.value.map(book => book.id === next.book.id ? next.book : book)
    if (!next.jobs.some(item => item.id === jobId.value)) {
      jobId.value = (next.jobs.find(item => !terminal.has(item.status)) ?? next.jobs[0])?.id ?? ''
    }
  }

  async function refresh(force = false) {
    const id = bookId.value
    if (!id) return
    if (reading && !force) {
      refreshAgain = true
      return
    }
    reading?.abort()
    const controller = new AbortController()
    reading = controller
    try {
      const next = await api.book(id, controller.signal)
      if (!controller.signal.aborted && bookId.value === id) updateView(next)
    } catch (cause) {
      if (!controller.signal.aborted) reportError(cause)
    } finally {
      if (reading === controller) {
        reading = undefined
        loading.value = false
        if (refreshAgain) {
          refreshAgain = false
          queueRefresh()
        }
      }
    }
  }

  function queueRefresh() {
    if (refreshTimer !== undefined) return
    refreshTimer = setTimeout(() => {
      refreshTimer = undefined
      void refresh()
    }, 350)
  }

  async function selectBook(id: string) {
    if (bookId.value === id) return
    reading?.abort()
    error.value = ''
    notice.value = ''
    view.value = null
    jobId.value = ''
    bookId.value = id
    loading.value = Boolean(id)
    localStorage.setItem('v3-current-book', id)
    await refresh(true)
  }

  function selectJob(item: Job) {
    jobId.value = item.id
  }

  async function updateHealth() {
    health.value = await api.health().catch(() => null)
  }

  async function run(action: () => Promise<void>) {
    if (pending.value) return
    pending.value = true
    error.value = ''
    notice.value = ''
    try {
      await action()
    } catch (cause) {
      reportError(cause)
      await refresh(true)
    } finally {
      pending.value = false
    }
  }

  onMounted(async () => {
    void updateHealth()
    poll = setInterval(() => {
      void updateHealth()
      if (activeJob.value && activeStream.has(activeJob.value.status)) void refresh()
    }, 5000)
    try {
      books.value = await api.books()
      const previous = localStorage.getItem('v3-current-book')
      const first = books.value.find(item => item.id === previous) ?? books.value[0]
      if (first) await selectBook(first.id)
    } catch (cause) {
      reportError(cause)
    } finally {
      loading.value = false
    }
  })

  onUnmounted(() => {
    reading?.abort()
    clearTimeout(refreshTimer)
    clearInterval(poll)
  })

  return { books, bookId, view, job, activeJob, health, mode, loading, pending, error, notice,
    selectBook, selectJob, setMode, refresh, queueRefresh, run, reportError }
}

