import { computed, onUnmounted, ref, shallowRef, watch, type Ref } from 'vue'
import { api } from '../api/client'
import { activeStream } from '../types/presentation'
import type { Job, JobTrace, LiveEvent } from '../types/runtime'

export function useJobEvents(job: Readonly<Ref<Job | null>>, queueRefresh: () => void) {
  const events = shallowRef<LiveEvent[]>([])
  const trace = shallowRef<JobTrace | null>(null)
  const traceError = ref('')
  const connection = ref<'off' | 'connecting' | 'live' | 'reconnecting' | 'closed'>('off')
  const jobId = computed(() => job.value?.id ?? '')
  const running = computed(() => Boolean(job.value && activeStream.has(job.value.status)))
  const history = new Map<string, { cursor: string; events: LiveEvent[] }>()
  let stream: EventSource | undefined
  let reading: AbortController | undefined
  let traceTimer: ReturnType<typeof setTimeout> | undefined
  let traceAgain = false

  async function refreshTrace() {
    const id = jobId.value
    if (!id) return
    if (reading) {
      traceAgain = true
      return
    }
    const controller = new AbortController()
    reading = controller
    try {
      const result = await api.trace(id, controller.signal)
      if (!controller.signal.aborted && jobId.value === id) {
        trace.value = result
        traceError.value = ''
      }
    } catch (cause) {
      if (!controller.signal.aborted) traceError.value = cause instanceof Error ? cause.message : String(cause)
    } finally {
      if (reading === controller) {
        reading = undefined
        if (traceAgain) {
          traceAgain = false
          queueTrace()
        }
      }
    }
  }

  function queueTrace() {
    if (traceTimer !== undefined) return
    traceTimer = setTimeout(() => {
      traceTimer = undefined
      void refreshTrace()
    }, 550)
  }

  function connect(id: string) {
    stream?.close()
    const saved = history.get(id) ?? { cursor: '0', events: [] }
    history.set(id, saved)
    events.value = saved.events
    connection.value = 'connecting'
    const source = new EventSource(api.events(id, saved.cursor))
    stream = source
    source.onopen = () => {
      if (stream === source) connection.value = 'live'
    }
    source.onmessage = (message: MessageEvent<string>) => {
      if (stream !== source) return
      let item: LiveEvent
      try {
        item = JSON.parse(message.data) as LiveEvent
      } catch {
        return
      }
      if (item.kind === 'stream_closed') {
        connection.value = 'closed'
        source.close()
      } else if (message.lastEventId && /^\d+$/.test(message.lastEventId)
          && BigInt(message.lastEventId) > BigInt(saved.cursor)) {
        // Native reconnect forwards Last-Event-ID, explicit reopen uses after_id.
        saved.cursor = message.lastEventId
        saved.events = [...saved.events.slice(-299), item]
        events.value = saved.events
      }
      if (item.kind !== 'critic_started' && item.kind !== 'model_started' && item.kind !== 'tool_started') queueRefresh()
      queueTrace()
    }
    source.onerror = () => {
      if (stream !== source) return
      connection.value = source.readyState === EventSource.CLOSED ? 'closed' : 'reconnecting'
      queueRefresh()
      queueTrace()
    }
  }

  watch([jobId, running], ([id, nowRunning], previous) => {
    const [oldId, wasRunning] = previous ?? []
    if (id !== oldId) {
      stream?.close()
      stream = undefined
      reading?.abort()
      reading = undefined
      clearTimeout(traceTimer)
      traceTimer = undefined
      traceAgain = false
      trace.value = null
      traceError.value = ''
      events.value = []
      connection.value = 'off'
      if (id) {
        void refreshTrace()
        connect(id)
      }
    } else if (id && nowRunning && !wasRunning && stream?.readyState !== EventSource.OPEN) {
      connect(id)
      queueTrace()
    }
  }, { immediate: true })

  onUnmounted(() => {
    stream?.close()
    reading?.abort()
    clearTimeout(traceTimer)
  })

  return { events, trace, traceError, connection, refreshTrace }
}

