<script setup lang="ts">
import type { BookSummary, Health, Job } from '../types/runtime'
import { kindLabel, statusLabel, timeLabel } from '../types/presentation'

defineProps<{ books: BookSummary[]; bookId: string; jobs: Job[]; jobId?: string; health: Health | null }>()
const emit = defineEmits<{ create: []; book: [string]; job: [Job] }>()
</script>

<template>
  <aside class="sidebar" aria-label="作品和任务">
    <a class="brand" href="/">
      <span class="brand-mark" aria-hidden="true"><i></i><i></i><i></i></span>
      <span><strong>写作智能体</strong><small>作者工作台</small></span>
    </a>
    <button class="new" @click="emit('create')"><span aria-hidden="true">＋</span> 新建作品</button>
    <nav aria-label="我的作品">
      <h2>我的作品 <span>{{ books.length }}</span></h2>
      <button v-for="book in books" :key="book.id" :class="{ selected: book.id === bookId }"
        :aria-current="book.id === bookId ? 'true' : undefined" @click="emit('book', book.id)">
        <span class="file" aria-hidden="true"></span>
        <span class="truncate">{{ book.title }}</span>
      </button>
      <p v-if="!books.length">暂无作品</p>
    </nav>
    <nav aria-label="运行任务" class="jobs">
      <h2>运行任务 <span>{{ jobs.length }}</span></h2>
      <button v-for="job in jobs" :key="job.id" :class="{ selected: job.id === jobId }"
        :aria-current="job.id === jobId ? 'true' : undefined" @click="emit('job', job)">
        <span :class="['job-indicator', { running: job.status === 'running' || job.status === 'queued' }]"></span>
        <span class="job-text"><strong>{{ kindLabel[job.kind] }}</strong><small>{{ statusLabel[job.status] }}</small></span>
        <time>{{ timeLabel(job.created).slice(0, 5) }}</time>
      </button>
      <p v-if="!jobs.length">暂无运行记录</p>
    </nav>
    <footer>
      <a href="/legacy/">经典工作台 <span aria-hidden="true">↗</span></a>
      <p :title="health?.worker.error"><i :class="{ connected: health?.worker_alive }"></i>
         {{ health?.worker_alive ? '后台在线' : health ? '后台执行器未启动' : '等待后端连接' }}</p>
    </footer>
  </aside>
</template>

<style scoped>
.sidebar{background:var(--pine);color:#dee7df;display:flex;flex-direction:column;min-width:0;padding:24px 15px 16px;position:sticky;top:0;height:100dvh;overflow:auto}
.brand{display:flex;gap:11px;align-items:center;padding:4px 8px 0;color:#fff8e9;text-decoration:none}
.brand strong{display:block;font-family:var(--serif);font-size:18px;letter-spacing:.06em}
.brand small{display:block;margin-top:4px;font-size:10px;color:#b8c9ba;letter-spacing:.12em}
.brand-mark{border:1px solid #a9b89d80;border-radius:8px;display:grid;align-content:center;gap:4px;width:35px;height:38px;padding:7px;flex:none;transform:rotate(-7deg)}
.brand-mark i{height:1px;background:#e8d39f;display:block}.brand-mark i:last-child{width:60%}
.new{margin:26px 0 25px;background:#e6ecd9;border:0;color:#243b2d;text-align:left;padding:10px 12px;font-weight:700}
.new span{margin-right:5px}.new:hover{background:#f7f4e4}
nav h2{font-size:11px;letter-spacing:.1em;color:#a8b9a9;margin:0 8px 9px;display:flex;justify-content:space-between;font-weight:600}
nav button{width:100%;min-width:0;display:flex;align-items:center;gap:8px;text-align:left;background:transparent;color:#dde8de;border:1px solid transparent;padding:7px 8px;margin-bottom:2px}
nav button:hover,nav button.selected{background:#ffffff12;border-color:#dfedce28;color:white}
nav p{font-size:12px;color:#b2c3b6;margin:8px}
.jobs{margin-top:24px}
.file{width:10px;height:13px;border:1px solid #b5c7b7;border-radius:2px;flex:none}
.truncate{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.job-text{flex:1;min-width:0;display:grid}.job-text strong{font-size:12px}.job-text small,time{font-size:10px;color:#adbfb1}
.job-indicator,footer i{width:6px;height:6px;border-radius:50%;background:#819085;display:inline-block;flex:none}
.job-indicator.running,footer i.connected{background:#b6d698;box-shadow:0 0 0 3px #b6d6982a}
footer{margin-top:auto;padding:18px 8px 0;font-size:12px}footer a{color:#dfebd7;text-decoration:none}footer a:hover{text-decoration:underline}
footer p{display:flex;align-items:center;gap:8px;color:#b3c3b7;margin:12px 0 0}
@media(max-width:940px){.sidebar{position:relative;height:auto;max-height:310px}.brand{display:none}.new{margin:0 0 13px}.jobs{margin-top:12px}}
</style>

