export type ReviewMode = 'single' | 'committee'
export type JobKind = 'write' | 'continue' | 'revise' | 'review' | 'replan' | 'compliance' | 'refresh_memory'
export type Stage = 'plan' | 'approve' | 'write' | 'extract' | 'review' | 'repair' | 'finish'
export type Status = 'queued' | 'running' | 'waiting_author' | 'paused' | 'recoverable_error'
  | 'candidate_ready' | 'revision_incomplete' | 'completed' | 'cancelled' | 'cleanup_pending' | 'cleanup_error'
export type CriticRole = 'continuity_critic' | 'editorial_critic' | 'compliance_critic'
export type ControlAction = 'pause' | 'resume' | 'cancel'

export interface Brief {
  premise: string
  chapter_count: number
  target_chars: number
  max_total_chars: number
  genre?: string
  pov?: string
  narrator_name?: string
  ending?: string
  constraints?: string
}
export interface PlanChapter {
  number: number
  goal: string
  target_chars: number
  connection?: string
  scenes?: string[]
  scene_tasks?: Array<{ event: string; target_chars?: number }>
}
export interface Plan extends Record<string, unknown> {
  title: string
  lead: string
  ending?: string
  chapters: PlanChapter[]
}
export interface BookSummary {
  id: string
  title: string
  brief: Brief
  version: number
  candidate: string | null
  accepted: string | null
}
export interface EditImpact {
  changed_chapters: number[]
  formatting_chapters: number[]
  dependent_chapters: number[]
  unknown_context_chapters: number[]
  review_chapters: number[]
  model_refresh_chapters: number[]
  reason: string
}
export interface Chapter {
  number: number
  text: string
  complete: boolean
}
export interface Revision {
  id: string
  title: string
  lead: string
  parent: string | null
  source: string | null
  chapters: Chapter[]
  complete: boolean
  impacts?: Array<{ chapter: number; changed_chapters: number[] }>
}
export interface Anchor {
  chapter?: number
  paragraph?: number
  paragraph_end?: number
  quote: string
  target?: string
  revision?: string
}
export interface Issue extends Anchor {
  id: string
  category: string
  status: string
  reason: string
  suggestion?: string
  related_evidence?: Anchor[]
  review_source?: string
  committee_severity?: string
  revision: string
  stale?: boolean
  advisory?: boolean
}
export interface Finding {
  critic_role: CriticRole
  category: string
  severity: string
  chapter: number
  paragraph_anchor: number | { start: number; end: number }
  quote: string
  issue_summary: string
  suggested_action: string
  action_detail: string
}
export interface CriticStats {
  critic_role: CriticRole
  elapsed_ms: number
  findings_count: number
  tool_calls: number
  tool_limit_reached: boolean
  input_tokens: number | null
  output_tokens: number | null
  total_tokens: number | null
  error: string | null
}
export interface Advisory {
  reason: 'out_of_role' | 'low_severity'
  mapped_domain: string
  finding: Finding
}
export interface ConflictResolution {
  winner_id: string
  winner_role: CriticRole
  winner_action: string
  disposition: 'conflict_note'
  finding: Finding
}
export interface Committee {
  revision: string
  complete: boolean
  roles: Partial<Record<CriticRole, CriticStats>>
  dropped_unanchored_count: number
  dropped_unanchored_evidence_count: number
  conflict_resolution_count: number
  conflict_resolutions: ConflictResolution[]
  advisory_notes: Advisory[]
  tool_calls: number
}
export interface QualityReport {
  revision: string
  stale?: boolean
  committee?: Committee
}
export interface Budget {
  calls: number
  tokens: number
  cost: number
  cost_known: boolean
  hard_calls?: number | null
  hard_tokens?: number | null
  hard_cost?: number | null
}
export interface Job {
  id: string
  book_id: string
  kind: JobKind
  status: Status
  stage: Stage
  budget: Budget
  revision: string | null
  review_mode?: ReviewMode | 'full' | 'local'
  review_scope?: 'full' | 'local'
  control?: 'pause' | 'cancel' | null
  error?: string | null
  notice?: string | null
  round?: number
  created: number
  updated: number
  scene_progress?: { chapter: number; done: number; total: number }
  quality_report?: QualityReport
}
export interface BookView {
  book: BookSummary & {
    plan: Plan | null
    issues: Issue[]
    quality_report?: QualityReport
    author_edit_plan?: EditImpact
  }
  candidate: Revision | null
  accepted: Revision | null
  jobs: Job[]
  plan_check: { state: 'ready' | 'needs_review'; problems: string[] }
  acceptance: { state: 'pending' | 'blocked' | 'passed'; reason?: string }
}
export interface Health {
  status: string
  worker_alive: boolean
  worker: { error?: string }
}
export interface ToolResult {
  ok: boolean
  person_found?: boolean
  entities?: number
  states?: number
  relations?: number
  chapter?: number
  characters?: number
  truncated?: boolean
  sources?: Anchor[]
}
export type EventPayload = Partial<CriticStats> & {
  outcome?: string
  node?: string
  status?: Status
  from_stage?: Stage
  to_stage?: Stage
  current?: Budget
  delta?: { calls: number; tokens: number; cost: number }
  tool_name?: string
  arguments?: Record<string, unknown>
  result?: ToolResult
  dropped_unanchored_count?: number
  dropped_unanchored_evidence_count?: number
  conflict_resolution_count?: number
  issues?: number
  advisory_count?: number
  usage?: { prompt_tokens?: number; completion_tokens?: number; total_tokens?: number }
}
export interface LiveEvent extends Partial<Committee> {
  id?: number
  event_id?: number
  kind: string
  event_type?: string
  time?: number
  stage?: Stage
  job_id?: string
  actor?: string
  span_id?: string | null
  parent_span_id?: string | null
  started_at?: number
  ended_at?: number | null
  duration_ms?: number | null
  payload?: EventPayload
  status?: Status
}
export interface TraceEvent {
  event_id: number
  job_id: string
  stage: Stage
  actor: string
  event_type: string
  started_at: number
  ended_at: number | null
  duration_ms: number | null
  span_id: string | null
  parent_span_id: string | null
  payload: EventPayload
}
export interface TraceSpan {
  span_id: string
  parent_span_id: string | null
  job_id: string
  stage: Stage
  actor: string
  kind: string
  started_at: number
  ended_at: number | null
  duration_ms: number | null
  outcome: string
  payload: EventPayload
}
export interface JobTrace {
  job_id: string
  status: Status
  stage: Stage
  clock: 'unix_seconds'
  events: TraceEvent[]
  spans: TraceSpan[]
  parallel: {
    critic_spans: number; max_concurrency: number
    sum_duration_ms: number; occupied_ms: number; overlap_ms: number
  }
  tool_calls: TraceSpan[]
  usage: {
    requests: number; usage_calls: number; input_tokens: number; output_tokens: number; total_tokens: number
    usage_priced_rmb: number; reserved_rmb: number; unknown_requests: number; pending_requests: number
  }
  budget: Budget
  arbitration: {
    runs: EventPayload[]; dropped_unanchored_count: number; dropped_unanchored_evidence_count: number
    conflict_resolution_count: number; advisory_count: number
  }
}

