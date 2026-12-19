<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { ApiError, api } from '../api/client'
import { applyLoadedAxis, pushToast } from '../stores/wwrStore'

const emit = defineEmits<{
  loaded: []
}>()

const promptText = ref('')
const loadingPrompt = ref(false)
const showPromptPreview = ref(false)
const copied = ref(false)

const rawJson = ref('')
const importing = ref(false)
const errorIssues = ref<string[]>([])

async function fetchPrompt(): Promise<void> {
  loadingPrompt.value = true
  try {
    const res = await api.getAiPrompt()
    promptText.value = res.prompt || ''
  } catch (err) {
    pushToast('error', `获取 AI 提示词失败: ${err instanceof Error ? err.message : ''}`)
  } finally {
    loadingPrompt.value = false
  }
}

async function copyPrompt(): Promise<void> {
  if (!promptText.value) {
    await fetchPrompt()
  }
  if (!promptText.value) return
  try {
    await navigator.clipboard.writeText(promptText.value)
  } catch {
    const ta = document.createElement('textarea')
    ta.value = promptText.value
    document.body.appendChild(ta)
    ta.select()
    document.execCommand('copy')
    document.body.removeChild(ta)
  }
  copied.value = true
  pushToast('success', 'AI 转轴 Prompt 已复制到剪贴板')
  window.setTimeout(() => {
    copied.value = false
  }, 2000)
}

function stripMarkdownFence(text: string): string {
  const trimmed = text.trim()
  const match = trimmed.match(/^```(?:json)?\s*([\s\S]*?)\s*```$/i)
  return match ? match[1].trim() : trimmed
}

async function onImport(): Promise<void> {
  errorIssues.value = []
  const cleaned = stripMarkdownFence(rawJson.value)
  if (!cleaned) {
    errorIssues.value = ['请先粘贴 AI 生成的 JSON 内容']
    return
  }

  importing.value = true
  try {
    const res = await api.importJson(cleaned)
    applyLoadedAxis(res.axis, res.map, res.path ?? null, res.warnings)
    pushToast('success', `JSON 校验通过，已导入 ${res.axis.actions.length} 条动作`)
    rawJson.value = ''
    emit('loaded')
  } catch (err) {
    if (err instanceof ApiError) {
      errorIssues.value = err.issues.length > 0 ? err.issues : [err.message]
    } else {
      errorIssues.value = [err instanceof Error ? err.message : '导入失败']
    }
  } finally {
    importing.value = false
  }
}

onMounted(() => {
  void fetchPrompt()
})
</script>

<template>
  <section aria-label="AI 转轴助手" class="velvet-card flex flex-col">
    <div class="flex flex-wrap justify-between items-center gap-2.5 px-4 py-3.5 border-b border-[#3A2A30]">
      <h2 class="m-0 flex flex-wrap items-baseline gap-2.5">
        <span class="serif text-[20px] leading-none">AI 转轴助手</span>
      </h2>
      <div class="flex gap-2">
        <button
          type="button"
          class="min-h-[40px] px-4 bg-transparent text-[#EDE6E3] border border-[#6A5058] text-[14px] cursor-pointer hover:bg-[#1E1520] transition-colors"
          @click="showPromptPreview = !showPromptPreview"
        >
          {{ showPromptPreview ? '收起提示词' : '查看提示词' }}
        </button>
        <button
          type="button"
          class="min-h-[40px] px-4 bg-transparent text-[#E0435F] border border-[#E0435F] text-[14px] cursor-pointer hover:bg-[#2A1218] transition-colors disabled:opacity-45"
          :disabled="loadingPrompt"
          @click="copyPrompt"
        >
          {{ copied ? '已复制' : '一键复制提示词' }}
        </button>
      </div>
    </div>

    <textarea
      v-if="showPromptPreview"
      :value="loadingPrompt ? '正在加载...' : promptText"
      readonly
      rows="6"
      class="num m-4 mb-0 p-3 bg-[#0D0A0E] border border-[#4C3A41] text-[11.5px] leading-relaxed text-[#C9B9BE] resize-y outline-none"
    />

    <div class="flex flex-wrap gap-4 p-4">
      <label class="flex-[999_1_420px] min-w-0 flex flex-col gap-1.5 text-[13px] text-[#9C8F93]">
        粘贴 JSON
        <textarea
          v-model="rawJson"
          rows="7"
          placeholder="在此粘贴 AI 生成的 JSON"
          class="num p-3 bg-[#0D0A0E] border border-[#4C3A41] text-[#D8CFCC] text-[13px] leading-[1.7] resize-y outline-none focus:border-[#E0435F]"
        />
      </label>

      <div class="flex-[1_1_280px] min-w-0 flex flex-col gap-2.5">
        <div
          v-if="errorIssues.length > 0"
          class="border border-[#5A2230] bg-[#1F1016] px-3.5 py-3 flex flex-col gap-1.5"
        >
          <span class="text-[14px] text-[#E0435F]">校验没通过（{{ errorIssues.length }} 项）</span>
          <span
            v-for="(issue, idx) in errorIssues"
            :key="idx"
            class="num text-[12px] text-[#D8CFCC] leading-[1.7] break-all"
          >{{ issue }}</span>
        </div>

        <button
          type="button"
          class="min-h-[48px] bg-[#E0435F] text-[#0D0A0E] border-0 font-bold text-[15px] tracking-[0.08em] cursor-pointer hover:bg-[#ec5a73] transition-colors disabled:opacity-45"
          :disabled="importing"
          @click="onImport"
        >
          {{ importing ? '校验中...' : '校验并导入' }}
        </button>
      </div>
    </div>
  </section>
</template>
