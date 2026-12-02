import type {
  BookSummary, BookView, Brief, ControlAction, Health, Job, JobKind, JobTrace, Plan, ReviewMode, Revision,
} from '../types/runtime'

const base = '/api/v2'
const bookPath = (id: string) => '/books/' + encodeURIComponent(id)
const jobPath = (id: string) => '/jobs/' + encodeURIComponent(id)

async function request<T>(path: string, body?: object, signal?: AbortSignal): Promise<T> {
  const response = await fetch(base + path, body === undefined ? { signal } : {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body), signal,
  })
  if (!response.ok) {
    const error = await response.json().catch(() => null)
    const detail = error?.detail
    if (typeof detail === 'string') throw new Error(detail)
    if (Array.isArray(detail)) throw new Error(detail.map(item => item.msg).join('；'))
    throw new Error('请求失败（HTTP ' + response.status + '）')
  }
  return response.json() as Promise<T>
}

export interface CreateJob {
  expected_version: number
  kind: JobKind
  instruction: string
  idempotency_key: string
  review_mode: ReviewMode
  review_scope: 'full' | 'local'
  chapter_scope: number[] | null
  workflow: 'standard' | 'review_revise_accept'
}

export const api = {
  books: (signal?: AbortSignal) => request<BookSummary[]>('/books', undefined, signal),
  book: (id: string, signal?: AbortSignal) => request<BookView>(bookPath(id), undefined, signal),
  createBook: (title: string, brief: Brief) => request<BookSummary>('/books', { title, brief }),
  createJob: (id: string, body: CreateJob) => request<Job>(bookPath(id) + '/jobs', body),
  control: (id: string, action: ControlAction) => request<Job>(jobPath(id) + '/' + action, {}),
  approve: (id: string, version: number, plan?: Plan) =>
    request<Job>(jobPath(id) + '/decisions', { action: 'approve_outline', expected_version: version, plan }),
  saveChapter: (id: string, version: number, number: number, text: string) =>
    request<Revision>(bookPath(id) + '/chapter-edits', { expected_version: version, number, text }),
  version: (id: string, revision: string, signal?: AbortSignal) =>
    request<Revision>(bookPath(id) + '/versions/' + encodeURIComponent(revision), undefined, signal),
  adopt: (id: string, revision: string, version: number, reason?: string) =>
    request<BookSummary>(bookPath(id) + '/proposals/' + encodeURIComponent(revision) + '/adopt', {
      expected_version: version, mode: reason === undefined ? 'reviewed' : 'author_override', reason,
    }),
  export: (id: string, version: number) =>
    request<{ path: string; text: string }>(bookPath(id) + '/exports', { expected_version: version }),
  trace: (id: string, signal?: AbortSignal) => request<JobTrace>(jobPath(id) + '/trace', undefined, signal),
  events: (id: string, cursor: string) => base + jobPath(id) + '/events?after_id=' + encodeURIComponent(cursor),
  health: (signal?: AbortSignal) => request<Health>('/health', undefined, signal),
}

