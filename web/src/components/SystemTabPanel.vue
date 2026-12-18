<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { api } from '../api/client'
import {
  fetchHealth,
  pushToast,
  refreshFullState,
  setResourceProgress,
  useWwrStore,
} from '../stores/wwrStore'
import type { ResourceMirrorPreset, SelfTestResponse } from '../types/wwr'

const DEFAULT_MIRRORS: ResourceMirrorPreset[] = [
  { id: 'direct', label: 'GitHub 直连（默认）', prefix: '' },
]

// 已失效的公共镜像，不再出现在下拉里
const DEAD_MIRROR_IDS = new Set(['ghfast', 'ghproxy', 'gitclone'])

const CUSTOM_MIRROR_KEY = '__custom__'

const {
  health,
  runtime,
  wsStatus,
  resourceProgress,
  resourceDoneSeq,
  lastResourceMessage,
  lastResourceError,
} = useWwrStore()

const starting = ref(false)
const localMessage = ref('')
const localError = ref(false)
const testing = ref(false)
const result = ref<SelfTestResponse | null>(null)
const showChecks = ref(false)

const selectedMirror = ref<string>('direct')
const customMirror = ref<string>('')
const mirrorDirty = ref(false)

let pollTimer: number | null = null

const mirrorOptions = computed<ResourceMirrorPreset[]>(() => {
  const list = runtime.resources?.mirrors
  if (Array.isArray(list)) {
    const usable = list.filter((m) => !DEAD_MIRROR_IDS.has(m.id))
    if (usable.length > 0) return usable
  }
  return DEFAULT_MIRRORS
})

const resourcesPresent = computed(() => {
  const r = runtime.resources as Record<string, unknown> | undefined
  if (!r) return false
  if (typeof r.present === 'boolean') return r.present
  if (typeof r.ready === 'boolean') return r.ready
  return false
})

const isUpdating = computed(() => starting.value || resourceProgress.value.active)

const packFileInput = ref<HTMLInputElement | null>(null)

// 资源来自资源包时显示做包日期
const packCreated = computed(() => {
  const created = runtime.resources?.pack?.created
  return typeof created === 'string' && created ? created.slice(0, 10) : ''
})

const determinatePercent = computed<number | null>(() => {
  const p = resourceProgress.value.percent
  if (typeof p !== 'number' || Number.isNaN(p)) return null
  return Math.max(0, Math.min(100, Math.round(p)))
})

const progressMessage = computed(() => {
  const msg = resourceProgress.value.message?.trim()
  return msg || '正在连接远程仓库...'
})

const displayMessage = computed(() => localMessage.value || lastResourceMessage.value)
const displayError = computed(() =>
  localMessage.value ? localError.value : lastResourceError.value,
)

const failedCount = computed(() => {
  if (!result.value) return 0
  return result.value.checks.filter((c) => !c.ok).length
})

function syncMirrorFromServer(): void {
  if (mirrorDirty.value) return
  const raw = runtime.resources?.mirror
  if (typeof raw !== 'string' || !raw.trim()) return
  const val = raw.trim()
  if (DEAD_MIRROR_IDS.has(val)) {
    selectedMirror.value = 'direct'
    return
  }
  const isPreset = mirrorOptions.value.some((m) => m.id === val)
  if (isPreset) {
    selectedMirror.value = val
  } else {
    selectedMirror.value = CUSTOM_MIRROR_KEY
    customMirror.value = val
  }
}

function stopFallbackPoll(): void {
  if (pollTimer !== null) {
    window.clearInterval(pollTimer)
    pollTimer = null
  }
}

function startFallbackPoll(): void {
  stopFallbackPoll()
  pollTimer = window.setInterval(() => {
    if (!resourceProgress.value.active) {
      stopFallbackPoll()
      return
    }
    if (wsStatus.value !== 'open') {
      void refreshFullState(true)
    }
  }, 1500)
}

function onMirrorUserChange(): void {
  mirrorDirty.value = true
}

function resolveSelectedMirror(): string | null {
  if (selectedMirror.value === CUSTOM_MIRROR_KEY) {
    const trimmed = customMirror.value.trim()
    if (!trimmed) return null
    return trimmed
  }
  return selectedMirror.value || 'direct'
}

async function runSelftest(autoExpandOnFail = false): Promise<void> {
  testing.value = true
  try {
    result.value = await api.selftest()
    if (autoExpandOnFail && result.value.checks.some((c) => !c.ok)) {
      showChecks.value = true
    }
  } catch (err) {
    pushToast('error', `自检请求失败: ${err instanceof Error ? err.message : ''}`)
  } finally {
    testing.value = false
  }
}

async function onUpdateResources(): Promise<void> {
  if (isUpdating.value) return

  const mirror = resolveSelectedMirror()
  if (selectedMirror.value === CUSTOM_MIRROR_KEY && !mirror) {
    pushToast('warn', '请先输入自定义镜像前缀地址（如 https://mirror.example.com/）')
    return
  }

  starting.value = true
  localMessage.value = ''
  localError.value = false
  try {
    const res = await api.updateResources({
      force: true,
      mirror,
      async_run: true,
    })

    if (res.started === true) {
      mirrorDirty.value = false
      if (!resourceProgress.value.active) {
        setResourceProgress({
          active: true,
          stage: 'preparing',
          percent: null,
          message: '正在连接镜像源并准备同步...',
        })
      }
      startFallbackPoll()
      return
    }

    if (res.started === false) {
      const msg = typeof res.message === 'string' && res.message ? res.message : '资源更新正在进行中'
      pushToast('info', msg)
      startFallbackPoll()
      return
    }

    // Fallback: synchronous response (e.g. immediate error or legacy backend)
    const msg = typeof res.message === 'string' ? res.message : '游戏资源更新完成'
    const isErr = res.status === 'error'
    localMessage.value = msg
    localError.value = isErr
    setResourceProgress({ active: false, stage: isErr ? 'error' : 'done', percent: null, message: msg })
    pushToast(isErr ? 'error' : 'success', msg)
    await refreshFullState(true)
    await runSelftest()
  } catch (err) {
    const msg = err instanceof Error ? err.message : '更新失败'
    localMessage.value = msg
    localError.value = true
    setResourceProgress({ active: false, stage: 'error', percent: null, message: msg })
    pushToast('error', `资源更新失败: ${msg}`)
  } finally {
    starting.value = false
  }
}

function onPickResourcePack(): void {
  if (isUpdating.value) return
  packFileInput.value?.click()
}

async function onResourcePackChosen(ev: Event): Promise<void> {
  const input = ev.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (!file) return
  starting.value = true
  localMessage.value = ''
  localError.value = false
  setResourceProgress({ active: true, stage: 'importing', percent: null, message: '正在上传资源包...' })
  try {
    const res = await api.importResourcePack(file)
    const isErr = res.status !== 'imported'
    const msg = typeof res.message === 'string' && res.message ? res.message : isErr ? '导入失败' : '资源包已导入'
    localMessage.value = msg
    localError.value = isErr
    setResourceProgress({ active: false, stage: isErr ? 'error' : 'done', percent: null, message: msg })
    pushToast(isErr ? 'error' : 'success', msg)
    await refreshFullState(true)
    await runSelftest(false)
  } catch (err) {
    const msg = err instanceof Error ? err.message : '导入失败'
    localMessage.value = msg
    localError.value = true
    setResourceProgress({ active: false, stage: 'error', percent: null, message: msg })
    pushToast('error', `导入资源包失败: ${msg}`)
  } finally {
    starting.value = false
  }
}

watch(
  () => runtime.resources?.mirror,
  () => {
    syncMirrorFromServer()
  },
  { immediate: true },
)

watch(resourceDoneSeq, (seq, prev) => {
  if (seq !== prev) {
    localMessage.value = ''
    stopFallbackPoll()
    void runSelftest(false)
  }
})

watch(
  () => resourceProgress.value.active,
  (active) => {
    if (!active) {
      stopFallbackPoll()
    }
  },
)

onMounted(() => {
  syncMirrorFromServer()
  void fetchHealth()
  void runSelftest(false)
  if (resourceProgress.value.active) {
    startFallbackPoll()
  }
})

onBeforeUnmount(() => {
  stopFallbackPoll()
})
</script>

<template>
  <div class="border-b border-dashed border-[#33252B] md:border-b-0 md:border-r flex flex-col">
    <div class="px-[18px] py-3.5 flex flex-col gap-2.5 border-b border-dashed border-[#33252B]">
    <div class="flex justify-between items-center gap-2.5">
      <span class="text-[15px]">地图与头像资源</span>
      <span class="text-[13px]" :class="resourcesPresent ? 'text-[#5FB3BF]' : 'text-[#E0435F]'">
        {{ resourcesPresent ? '✓ 已就绪' : '未下载' }}
      </span>
    </div>
    <div v-if="packCreated" class="text-[12px] text-[#9C8F93] num">资源包 {{ packCreated }}</div>
    <div class="flex gap-1.5">
      <button
        type="button"
        class="flex-1 min-h-[40px] bg-transparent text-[#EDE6E3] border border-[#6A5058] text-[13px] cursor-pointer hover:bg-[#1E1520] disabled:opacity-45"
        :disabled="isUpdating"
        @click="onUpdateResources"
      >
        {{ isUpdating ? '同步中...' : resourcesPresent ? '检查更新' : '下载资源' }}
      </button>
      <button
        type="button"
        class="flex-1 min-h-[40px] bg-transparent text-[#EDE6E3] border border-[#6A5058] text-[13px] cursor-pointer hover:bg-[#1E1520] disabled:opacity-45"
        :disabled="isUpdating"
        @click="onPickResourcePack"
      >
        导入资源包
      </button>
      <input
        ref="packFileInput"
        type="file"
        accept=".zip"
        class="hidden"
        @change="onResourcePackChosen"
      />
    </div>

    <div class="flex flex-wrap items-center gap-2">
      <label for="wwr-resource-mirror" class="text-[12px] text-[#9C8F93] shrink-0">镜像源</label>
      <select
        id="wwr-resource-mirror"
        v-model="selectedMirror"
        class="paper-select text-[12.5px] py-1.5 flex-1 min-w-[140px]"
        :disabled="isUpdating"
        @change="onMirrorUserChange"
      >
        <option v-for="m in mirrorOptions" :key="m.id" :value="m.id">{{ m.label }}</option>
        <option :value="CUSTOM_MIRROR_KEY">自定义镜像...</option>
      </select>
      <input
        v-if="selectedMirror === CUSTOM_MIRROR_KEY"
        v-model="customMirror"
        type="text"
        class="paper-input text-[12.5px] py-1.5 w-full"
        placeholder="https://mirror.example.com/"
        :disabled="isUpdating"
        @input="mirrorDirty = true"
      />
    </div>

    <div v-if="isUpdating" class="space-y-1.5">
      <div class="h-[6px] w-full bg-[#2A1F25] overflow-hidden relative">
        <div
          v-if="determinatePercent !== null"
          class="h-full bg-[#5FB3BF] transition-all duration-200 ease-out"
          :style="{ width: `${determinatePercent}%` }"
        />
        <div v-else class="wwr-progress-indeterminate h-full bg-[#5FB3BF]" />
      </div>
      <div class="flex items-baseline justify-between gap-3 text-[12px] text-[#9C8F93]">
        <span class="break-words">{{ progressMessage }}</span>
        <span v-if="determinatePercent !== null" class="num tabular shrink-0 text-[#5FB3BF]">
          {{ determinatePercent }}%
        </span>
      </div>
    </div>
    <div
      v-else-if="displayMessage"
      class="text-[12.5px] break-words"
      :class="displayError ? 'text-[#E0435F]' : 'text-[#5FB3BF]'"
    >
      {{ displayMessage }}
    </div>
  </div>

    <div class="px-[18px] py-3.5 flex flex-col gap-2.5">
    <div class="flex justify-between items-center gap-2.5">
      <span class="text-[15px]">运行环境</span>
      <span v-if="result" class="text-[13px]" :class="failedCount === 0 ? 'text-[#5FB3BF]' : 'text-[#E8B54A]'">
        {{ failedCount === 0 ? '✓ 全部正常' : `${failedCount} 项待处理` }}
      </span>
      <span v-else-if="testing" class="text-[13px] text-[#9C8F93]">检测中...</span>
    </div>

    <button
      type="button"
      class="min-h-[40px] bg-transparent text-[#EDE6E3] border border-[#6A5058] text-[13px] cursor-pointer hover:bg-[#1E1520] disabled:opacity-45"
      :disabled="testing"
      @click="runSelftest(true)"
    >
      {{ testing ? '自检中...' : '重新自检' }}
    </button>

    <div class="flex items-center justify-between gap-2 text-[12px] text-[#9C8F93]">
      <span class="num">WWR {{ health?.version || '--' }} · {{ health?.admin ? '管理员权限' : '普通权限' }}</span>
      <button
        type="button"
        class="text-[12px] text-[#9C8F93] hover:text-[#EDE6E3] underline underline-offset-2 bg-transparent border-0 cursor-pointer"
        @click="showChecks = !showChecks"
      >
        {{ showChecks ? '收起明细' : '查看明细' }}
      </button>
    </div>

    <div v-if="showChecks && result" class="divide-y divide-[#2A1F25] border-t border-[#3A2A30]">
      <div
        v-for="chk in result.checks"
        :key="chk.name"
        class="py-1.5 flex items-baseline justify-between gap-3 text-[12px]"
      >
        <div class="flex items-baseline gap-2 min-w-0">
          <span class="font-semibold shrink-0" :class="chk.ok ? 'text-[#5FB3BF]' : 'text-[#E0435F]'">
            {{ chk.ok ? '✓' : '✕' }}
          </span>
          <span class="text-[#EDE6E3] shrink-0">{{ chk.name }}</span>
          <span class="num text-[11px] text-[#9C8F93] truncate">{{ chk.detail }}</span>
        </div>
        <span class="text-[11px] shrink-0" :class="chk.ok ? 'text-[#9C8F93]' : 'text-[#E0435F] font-medium'">
          {{ chk.ok ? '正常' : '未就绪' }}
        </span>
      </div>
    </div>
    </div>
  </div>
</template>

<style scoped>
.wwr-progress-indeterminate {
  position: absolute;
  top: 0;
  bottom: 0;
  width: 38%;
  border-radius: 9999px;
  animation: wwr-indeterminate-slide 1.35s ease-in-out infinite;
}

@keyframes wwr-indeterminate-slide {
  0% {
    transform: translateX(-110%);
  }
  100% {
    transform: translateX(310%);
  }
}
</style>
