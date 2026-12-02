import type { CriticRole, JobKind, Stage, Status } from './runtime'

export const terminal = new Set<Status>(['candidate_ready', 'revision_incomplete', 'completed', 'cancelled'])
export const activeStream = new Set<Status>(['queued', 'running', 'cleanup_pending'])
export const busy = new Set<Status>(['queued', 'running', 'cleanup_pending', 'cleanup_error'])
export const stageLabel: Record<Stage, string> = {
  plan: '大纲规划', approve: '确认大纲', write: '章节写作', extract: '故事状态',
  review: '审稿', repair: '修订', finish: '整理交付',
}
export const statusLabel: Record<Status, string> = {
  queued: '已排队', running: '运行中', waiting_author: '等待作者确认', paused: '已暂停',
  recoverable_error: '待恢复', candidate_ready: '候选已就绪', revision_incomplete: '修订未完成',
  completed: '已完成', cancelled: '已停止', cleanup_pending: '准备重写中', cleanup_error: '重写准备失败',
}
export const kindLabel: Record<JobKind, string> = {
  write: '创作', continue: '续写', revise: '修订', review: '整稿审查', replan: '重新规划',
  compliance: '合规检查', refresh_memory: '整理故事状态',
}
export const critics: ReadonlyArray<{ id: CriticRole; label: string; name: string; tone: string }> = [
  { id: 'continuity_critic', label: '连续性', name: '连续性审计', tone: 'continuity' },
  { id: 'editorial_critic', label: '编辑', name: '节奏与文风', tone: 'editorial' },
  { id: 'compliance_critic', label: '合规', name: '合规与结构', tone: 'compliance' },
]
export const actorLabel = (actor: string) =>
  critics.find(item => item.id === actor)?.name ?? ({ worker: '执行器', arbiter: '主编仲裁', budget: '预算' }[actor] ?? actor)
export const numeral = (value: number | null | undefined) => value == null ? '—' : value.toLocaleString('zh-CN')
export const duration = (ms: number | null | undefined) => ms == null ? '进行中' :
  ms >= 1000 ? (ms / 1000).toFixed(2) + ' s' : ms.toFixed(ms < 10 ? 1 : 0) + ' ms'
export const timeLabel = (at?: number | null) => at ?
  new Date(at * 1000).toLocaleTimeString('zh-CN', { hour12: false }) : '—'
export const countChars = (text: string) => Array.from(text.replace(/\s/g, '')).length
export const paragraphs = (text: string) => text.split(/\r\n|[\n\r\v\f\u001c-\u001e\u0085\u2028\u2029]/)
  .map(line => line.trim()).filter(Boolean)

