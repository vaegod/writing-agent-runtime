<script setup lang="ts">
import { onMounted, ref } from 'vue'

defineProps<{ title: string; locked?: boolean }>()
const emit = defineEmits<{ close: [] }>()
const dialog = ref<HTMLDialogElement | null>(null)
onMounted(() => dialog.value?.showModal())
</script>

<template>
  <dialog ref="dialog" aria-label="工作台操作" @cancel.prevent="!locked && emit('close')">
    <div class="dialog-head">
      <h2>{{ title }}</h2>
      <button class="icon-button" aria-label="关闭" :disabled="locked" @click="emit('close')">×</button>
    </div>
    <slot />
  </dialog>
</template>

<style scoped>
dialog{width:min(640px,calc(100vw - 28px));max-height:88dvh;border:1px solid var(--line);border-radius:18px;padding:25px;background:var(--paper);color:var(--ink);box-shadow:0 24px 90px #15271f44;overflow:auto}
dialog::backdrop{background:#18291f77;backdrop-filter:blur(3px)}
.dialog-head{display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:18px}
h2{margin:0;font-family:var(--serif);font-size:25px}
.icon-button{padding:2px 10px;font-size:23px}
</style>

