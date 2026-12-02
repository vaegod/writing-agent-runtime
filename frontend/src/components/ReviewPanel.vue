<script setup lang="ts">
import { computed, ref } from 'vue'
import { actorLabel, critics } from '../types/presentation'
import type { Anchor, BookView, Committee, Finding, Issue } from '../types/runtime'

const props = defineProps<{ view: BookView; committee?: Committee; pending: boolean; canAdopt: boolean; canRevise: boolean }>()
const emit = defineEmits<{ locate: [Anchor]; revise: []; compare: []; adopt: [] }>()
const tab = ref<'issues' | 'advisory' | 'conflicts'>('issues')
const issues = computed(() => props.view.book.issues.filter(item => !item.advisory))
const advisoryIssues = computed(() => props.view.book.issues.filter(item => item.advisory))
const advisory = computed(() => props.committee?.advisory_notes ?? [])
const conflicts = computed(() => props.committee?.conflict_resolutions ?? [])
const labels: Record<string, string> = {
  pending: '待判断', confirmed: '确认问题', invalid: '无效', retained: '作者保留', dismissed: '已排除', resolved: '已修复',
}
const actions: Record<string, string> = { delete: '删段', preserve: '保留', revise: '修订', manual_review: '人工复核' }
const acceptanceLabel = { passed: '验收通过', blocked: '验收未通过', pending: '待验收' }

function issueTone(item: Issue) {
  const role = critics.find(critic => critic.id === item.review_source)
  if (role) return role
  if (['合规', '原创', '格式', '投稿', '篇幅'].includes(item.category)) return critics[2]
  if (['因果', '视角', '重复', '设定', '时间线'].includes(item.category)) return critics[0]
  return critics[1]
}

function findingAnchor(finding: Finding): Anchor {
  const range = finding.paragraph_anchor
  return { chapter: finding.chapter, quote: finding.quote, revision: props.committee?.revision,
    paragraph: typeof range === 'number' ? range : range.start,
    paragraph_end: typeof range === 'number' ? range : range.end }
}
</script>

<template>
  <section class="surface review">
    <div class="section-title"><h2>审稿与采纳</h2><span class="pill" :class="{ pass: view.acceptance.state === 'passed' }">
      {{ acceptanceLabel[view.acceptance.state] }}</span></div>
    <p v-if="view.acceptance.reason" class="muted">{{ view.acceptance.reason }}</p>
    <div class="actions review-actions">
      <button :disabled="pending || !canRevise" @click="emit('revise')">配置修订</button>
      <button :disabled="pending || !view.candidate" @click="emit('compare')">对照候选稿</button>
      <button class="primary" :disabled="pending || !canAdopt" @click="emit('adopt')">人工采纳候选</button>
    </div>

    <div v-if="committee" class="arbiter-summary">
      <div><strong>{{ committee.dropped_unanchored_count }}</strong><span>锚点过滤</span></div>
      <div><strong>{{ committee.dropped_unanchored_evidence_count }}</strong><span>证据过滤</span></div>
      <div><strong>{{ committee.conflict_resolution_count }}</strong><span>冲突裁决</span></div>
      <p v-if="view.book.quality_report?.stale" class="muted">此委员会记录对应历史稿件。</p>
    </div>
    <nav class="subtabs" aria-label="审稿意见分类">
      <button :aria-pressed="tab === 'issues'" @click="tab = 'issues'">正式意见 <span>{{ issues.length }}</span></button>
      <button :aria-pressed="tab === 'advisory'" @click="tab = 'advisory'">非阻断建议 <span>{{ advisory.length + advisoryIssues.length }}</span></button>
      <button :aria-pressed="tab === 'conflicts'" @click="tab = 'conflicts'">冲突裁决 <span>{{ conflicts.length }}</span></button>
    </nav>
    <div v-if="tab === 'issues' || tab === 'advisory'">
      <div v-for="item in tab === 'issues' ? issues : advisoryIssues" :key="item.id" class="finding">
        <div class="finding-meta"><span :class="['pill', issueTone(item)?.tone]">{{ issueTone(item)?.label }} · {{ item.category }}</span>
          <span class="muted">{{ item.stale ? '历史意见' : (labels[item.status] ?? item.status) }}</span>
          <span v-if="item.committee_severity" class="muted">{{ item.committee_severity }}</span>
        </div>
        <p>{{ item.reason }}</p>
        <button v-if="item.quote" class="quote" @click="emit('locate', item)">
          <strong>{{ item.chapter ? '第 ' + item.chapter + ' 章' : item.target === 'title' ? '标题' : item.target === 'lead' ? '导语' : '原文' }}{{ item.paragraph ? ' · 第 ' + item.paragraph + ' 段' : '' }} ↗</strong>
          <span>{{ item.quote }}</span>
        </button>
        <p v-if="item.suggestion" class="muted">{{ item.suggestion }}</p>
        <button v-for="(ref, index) in item.related_evidence" :key="index" class="evidence"
          @click="emit('locate', { ...ref, revision: item.revision })">对照证据 · 第 {{ ref.chapter }} 章 ↗</button>
      </div>
      <template v-if="tab === 'advisory'">
        <div v-for="(item, index) in advisory" :key="index" class="finding">
          <div class="finding-meta"><span class="pill">{{ item.mapped_domain }}</span><span class="muted">{{ actorLabel(item.finding.critic_role) }}
            · {{ item.reason === 'low_severity' ? '轻微意见' : '超出角色职责' }}</span></div>
          <p>{{ item.finding.issue_summary }}</p>
          <button class="quote" @click="emit('locate', findingAnchor(item.finding))"><strong>第 {{ item.finding.chapter }} 章 ↗</strong><span>{{ item.finding.quote }}</span></button>
        </div>
      </template>
      <p v-if="tab === 'issues' ? !issues.length : !advisory.length && !advisoryIssues.length" class="muted empty-row">暂无{{ tab === 'issues' ? '正式意见' : '非阻断建议' }}。</p>
    </div>
    <div v-else>
      <div v-for="(item, index) in conflicts" :key="index" class="finding">
        <div class="finding-meta"><span class="pill compliance">动作冲突</span><span class="muted">{{ actorLabel(item.winner_role) }} · {{ actions[item.winner_action] ?? item.winner_action }}</span></div>
        <p>{{ actorLabel(item.finding.critic_role) }}提出{{ actions[item.finding.suggested_action] ?? item.finding.suggested_action }}，已转入冲突备注。</p>
        <p class="muted">{{ item.finding.issue_summary }}</p>
        <button class="quote" @click="emit('locate', findingAnchor(item.finding))"><strong>第 {{ item.finding.chapter }} 章 ↗</strong><span>{{ item.finding.quote }}</span></button>
      </div>
      <p v-if="!conflicts.length" class="muted empty-row">暂无冲突裁决。</p>
    </div>
  </section>
</template>

<style scoped>
.review{padding:24px}.review-actions{justify-content:flex-start;margin:14px 0 18px}
.arbiter-summary{display:flex;gap:0;flex-wrap:wrap;background:var(--surface);border:1px solid var(--line);border-radius:9px;margin:16px 0}
.arbiter-summary div{flex:1;min-width:75px;padding:13px;display:grid;gap:2px}.arbiter-summary div+div{border-left:1px solid var(--line)}
.arbiter-summary strong{font:600 20px var(--mono)}.arbiter-summary span,.finding-meta{font-size:12px}.arbiter-summary p{width:100%;padding:0 13px;margin:0 0 8px}
.finding{padding:13px 0;border-bottom:1px solid var(--line)}.finding:last-child{border-bottom:0}.finding-meta{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.finding p{margin:8px 0}.quote{width:100%;text-align:left;display:grid;gap:5px;border-left:3px solid var(--pine);background:var(--surface);overflow-wrap:anywhere}.quote span{font-family:var(--serif);white-space:pre-wrap}.quote strong{font-size:11px;color:var(--green)}
.evidence{margin:6px 5px 0 0;font-size:11px}.empty-row{padding:15px 0}
</style>

