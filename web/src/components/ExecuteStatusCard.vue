<script setup lang="ts">
import { computed } from 'vue'
import {
  runMark,
  runStart,
  runStop,
  runTogglePause,
  setClockMode,
  toggleRecording,
  useWwrStore,
} from '../stores/wwrStore'
import { actionKindLabel, CLOCK_MODE_OPTIONS, frameToTimecode } from '../utils/format'
import type { ClockMode } from '../types/wwr'

const emit = defineEmits<{
  startFrom: []
}>()

const { busy, runtime, axis } = useWwrStore()

// 录轴按钮开关（用户 2026-12-17 要求放回）
const RECORDING_ENABLED = true

const timecode = computed(() => frameToTimecode(runtime.clock.frame))

const speedLabel = computed(() => {
  if (runtime.hud.bullet || runtime.clock.bullet) return '子弹时间'
  const m = runtime.hud.speed_m || runtime.clock.speed_m || 1
  return m >= 1.5 ? '2X' : '1X'
})

const isBullet = computed(() => Boolean(runtime.hud.bullet || runtime.clock.bullet))

const rateText = computed(() => {
  const r = runtime.clock.rate_percent
  return r == null ? '--' : `${r}%`
})

// 费用条周期进度（phase / cycle_len）
const barRatio = computed<number | null>(() => {
  const p = runtime.clock.phase
  const c = runtime.clock.cycle_len
  if (p == null || c == null || c <= 0) return null
  return Math.max(0, Math.min(1, p / c))
})

const barPct = computed(() => (barRatio.value == null ? '0%' : `${Math.round(barRatio.value * 100)}%`))
const barText = computed(() => (barRatio.value == null ? '--' : barRatio.value.toFixed(2)))

const actions = computed(() => axis.value.actions)

const nextAction = computed(() => {
  const list = actions.value
  if (list.length === 0) return null
  if (runtime.current_action_id) {
    const cur = list.find((a) => a.id === runtime.current_action_id)
    if (cur) return cur
  }
  return (
    list.find(
      (a) =>
        a.enabled &&
        !['ok', 'failed', 'skipped'].includes(runtime.results[a.id]?.status ?? 'pending'),
    ) ?? null
  )
})

const nextIndex = computed(() => {
  const a = nextAction.value
  if (!a) return actions.value.length
  return actions.value.findIndex((x) => x.id === a.id) + 1
})

const sceneText = computed(() => {
  const stageCode = axis.value.meta.stage_code
  if (actions.value.length === 0) {
    return stageCode ? `关卡 ${stageCode}` : ''
  }
  const total = actions.value.length
  const cur = Math.min(Math.max(nextIndex.value, 1), total)
  const stage = stageCode ? ` · 关卡 ${stageCode}` : ''
  return `SCENE ${String(cur).padStart(2, '0')} / ${String(total).padStart(2, '0')}${stage}`
})

const nextTitle = computed(() => {
  if (actions.value.length === 0) return '还没有动作'
  const a = nextAction.value
  if (!a) return '全部完成'
  const unit = (a.unit || '').trim()
  const pos = (a.pos || '').trim().toUpperCase()
  const name = unit || (pos ? `${pos} 格` : '')
  const posTail = a.kind === 'deploy' && pos && unit ? ` · ${pos}` : ''
  return `#${nextIndex.value} ${actionKindLabel(a.kind)} ${name}${posTail}`.replace(/\s+$/, '')
})

const nextSub = computed(() => {
  const a = nextAction.value
  if (!a) return ''
  const gap = Math.max(0, a.frame - runtime.clock.frame)
  return `目标帧 ${a.frame} · 还差 ${gap} 帧`
})

function onClockModeChange(mode: ClockMode): void {
  if (axis.value.settings.clock_mode === mode) return
  void setClockMode(mode)
}

const errText = computed(() => {
  const warn = String(runtime.clock.warn || '')
  // 切记帧方式时的交接提示不展示
  if (runtime.error) return runtime.error
  return warn.includes('切换记帧方式') ? '' : warn
})
</script>

<template>
  <section aria-label="帧计数与控制" class="flex flex-wrap gap-4 min-w-0">
    <!-- 帧计数卡 -->
    <div class="velvet-card-2 scan flex-[999_1_380px] min-w-0 flex flex-col">
      <div class="slate" />
      <div
        v-if="sceneText"
        class="tw flex flex-wrap justify-between gap-2 px-[22px] pt-2.5 text-[12px] text-[#9C8F93] tracking-[0.1em]"
      >
        <span>{{ sceneText }}</span>
      </div>

      <div class="flex-1 px-[22px] py-3 flex flex-wrap items-center gap-x-8 gap-y-2.5 min-w-0">
        <div class="flex flex-col min-w-[190px]">
          <span class="display italic text-[17px] text-[#E0435F]">当前帧</span>
          <span class="display font-black text-[88px] leading-none tabular">{{ runtime.clock.frame }}</span>
        </div>

        <dl class="m-0 mb-0 min-w-0 grid grid-cols-4 gap-x-4 gap-y-2.5 text-[13px] flex-[1_1_300px]">
          <div class="col-span-2">
            <dt class="text-[#9C8F93]">时间</dt>
            <dd class="num mt-1 text-[22px] leading-snug">{{ timecode }}</dd>
          </div>
          <div class="col-span-2">
            <dt class="text-[#9C8F93]">倍速</dt>
            <dd class="mt-1 flex gap-1.5 leading-none">
              <span
                class="num inline-flex items-center justify-center min-w-[44px] h-[28px] text-[14px] border"
                :class="
                  !isBullet && speedLabel === '1X'
                    ? 'bg-[#E0435F] border-[#E0435F] text-[#0D0A0E]'
                    : 'bg-transparent border-[#6A5058] text-[#D8CFCC]'
                "
              >1X</span>
              <span
                class="num inline-flex items-center justify-center min-w-[44px] h-[28px] text-[14px] border"
                :class="
                  !isBullet && speedLabel === '2X'
                    ? 'bg-[#E0435F] border-[#E0435F] text-[#0D0A0E]'
                    : 'bg-transparent border-[#6A5058] text-[#D8CFCC]'
                "
              >2X</span>
              <span v-if="isBullet" class="inline-flex items-center text-[13px] text-[#E8B54A] font-medium ml-1">
                子弹时间
              </span>
            </dd>
          </div>
          <div class="col-span-2">
            <dt class="text-[#9C8F93]">回费</dt>
            <dd class="num mt-1 text-[22px] leading-snug">{{ rateText }}</dd>
          </div>
          <div class="col-span-2">
            <dt class="text-[#9C8F93]">负费</dt>
            <dd class="mt-1 text-[17px] leading-snug" :class="runtime.clock.neg_cost ? 'text-[#E0435F] font-medium' : ''">
              {{ runtime.clock.neg_cost ? '是' : '否' }}
            </dd>
          </div>
        </dl>
      </div>

      <div v-if="errText" class="mx-[22px] mb-2.5 px-3 py-2 text-[12.5px] text-[#E0435F] border border-[#5A2230] bg-[#2A1218] break-all">
        {{ errText }}
      </div>

      <!-- 计帧方式 -->
      <div class="px-[22px] pb-2.5 flex flex-wrap items-center gap-x-3 gap-y-2 min-w-0">
        <span class="text-[12px] text-[#9C8F93]">计帧方式</span>
        <div role="group" aria-label="计帧方式" class="flex">
          <button
            v-for="opt in CLOCK_MODE_OPTIONS"
            :key="opt.value"
            type="button"
            class="min-h-[30px] px-3 text-[12.5px] border -ml-px first:ml-0 cursor-pointer transition-colors disabled:opacity-45"
            :class="
              axis.settings.clock_mode === opt.value
                ? 'bg-[#E0435F] border-[#E0435F] text-[#0D0A0E] relative z-10'
                : 'bg-transparent border-[#6A5058] text-[#D8CFCC] hover:text-[#EDE6E3]'
            "
            :aria-pressed="axis.settings.clock_mode === opt.value"
            :disabled="busy"
            @click="onClockModeChange(opt.value)"
          >
            {{ opt.label }}
          </button>
        </div>
      </div>

      <!-- 费用条 -->
      <div class="px-[22px] pb-3 flex flex-col gap-1">
        <div class="tw flex justify-between text-[12px] text-[#9C8F93]">
          <span>费用条</span>
          <span class="num">{{ barText }}</span>
        </div>
        <div class="h-2 bg-[#0D0A0E] border border-[#3A2A30]">
          <div class="h-full bg-[#E0435F] transition-all duration-150" :style="{ width: barPct }" />
        </div>
      </div>

    </div>

    <!-- 右侧：下一个动作 + 控制按钮 -->
    <div class="flex-[1_1_280px] min-w-0 flex flex-col gap-2">
      <div class="velvet-card-2 px-3.5 py-2.5 flex flex-col gap-0.5">
        <span class="tw text-[11px] text-[#5FB3BF] tracking-[0.1em]">下一个动作</span>
        <span class="text-[16px] font-medium leading-tight">{{ nextTitle }}</span>
        <span v-if="nextSub" class="num text-[12px] leading-tight text-[#9C8F93]">{{ nextSub }}</span>
      </div>

      <div class="grid grid-cols-2 gap-1.5">
        <button
          type="button"
          class="col-span-2 min-h-[48px] bg-[#E0435F] text-[#0D0A0E] font-bold text-[16px] tracking-[0.14em] cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed hover:bg-[#ec5a73] transition-colors"
          :disabled="busy || runtime.recording || (runtime.running && !runtime.manual_paused)"
          @click="runStart()"
        >
          开始运行
        </button>

        <button
          type="button"
          class="min-h-[44px] bg-transparent text-[#EDE6E3] border border-[#6A5058] text-[14px] cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed hover:bg-[#1E1520] transition-colors"
          :disabled="busy"
          @click="runTogglePause()"
        >
          {{ runtime.manual_paused ? '▶ 继续' : '‖ 暂停' }}
        </button>

        <button
          type="button"
          class="min-h-[44px] bg-transparent text-[#E0435F] border border-[#5A2230] text-[14px] cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed hover:bg-[#2A1218] transition-colors"
          :disabled="busy || !runtime.running"
          @click="runStop()"
        >
          ■ 停止
        </button>

        <button
          type="button"
          class="min-h-[44px] bg-transparent text-[#EDE6E3] border border-[#3A2A30] text-[14px] cursor-pointer hover:border-[#6A5058] hover:bg-[#1E1520] transition-colors"
          @click="runMark()"
        >
          记当前帧
        </button>

        <button
          type="button"
          class="min-h-[44px] bg-transparent text-[#EDE6E3] border border-[#3A2A30] text-[14px] cursor-pointer hover:border-[#6A5058] hover:bg-[#1E1520] transition-colors"
          @click="emit('startFrom')"
        >
          中途起跑…
        </button>

        <button
          v-if="RECORDING_ENABLED"
          type="button"
          class="col-span-2 min-h-[44px] border text-[14px] cursor-pointer transition-colors disabled:opacity-40 disabled:cursor-not-allowed tabular"
          :class="
            runtime.recording
              ? 'border-[#5A2230] text-[#E0435F] bg-transparent hover:bg-[#2A1218]'
              : 'border-[#2B464C] text-[#5FB3BF] bg-transparent hover:bg-[#173036]'
          "
          :disabled="busy || (!runtime.recording && runtime.running)"
          :title="runtime.recording ? '停止自动录轴' : '开始自动录轴'"
          @click="toggleRecording()"
        >
          {{ runtime.recording ? `■ 停止录轴 (${runtime.recorded_count})` : '开始录轴' }}
        </button>
      </div>
    </div>
  </section>
</template>
