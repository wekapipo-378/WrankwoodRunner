<script setup lang="ts">
import { computed, ref } from 'vue'
import { api } from '../api/client'
import {
  pushToast,
  refreshFullState,
  runStart,
  useWwrStore,
} from '../stores/wwrStore'
import { clockModeLabel, frameToMmSsDec } from '../utils/format'

const emit = defineEmits<{
  started: []
}>()

const { runtime, axis, referencedUnits } = useWwrStore()

// ---- Calibration (Bidirectional Frame <-> Seconds, 30 fps = 1s) ----
const FPS = 30
const targetFrame = ref('')
const targetSeconds = ref('')
const frameOffset = ref('')
const startFromFrame = ref('')
const startFromSeconds = ref('')
const calibrating = ref(false)

function onTargetFrameInput(ev: Event): void {
  const raw = (ev.target as HTMLInputElement).value
  targetFrame.value = raw
  const trimmed = raw.trim()
  if (!trimmed) {
    targetSeconds.value = ''
    return
  }
  const f = Number(trimmed)
  if (Number.isFinite(f)) {
    targetSeconds.value = (f / FPS).toFixed(1)
  }
}

function onTargetSecondsInput(ev: Event): void {
  const raw = (ev.target as HTMLInputElement).value
  targetSeconds.value = raw
  const trimmed = raw.trim()
  if (!trimmed) {
    targetFrame.value = ''
    return
  }
  const s = Number(trimmed)
  if (Number.isFinite(s)) {
    targetFrame.value = String(Math.round(s * FPS))
  }
}

function onStartFrameInput(ev: Event): void {
  const raw = (ev.target as HTMLInputElement).value
  startFromFrame.value = raw
  const trimmed = raw.trim()
  if (!trimmed) {
    startFromSeconds.value = ''
    return
  }
  const f = Number(trimmed)
  if (Number.isFinite(f)) {
    startFromSeconds.value = (f / FPS).toFixed(1)
  }
}

function onStartSecondsInput(ev: Event): void {
  const raw = (ev.target as HTMLInputElement).value
  startFromSeconds.value = raw
  const trimmed = raw.trim()
  if (!trimmed) {
    startFromFrame.value = ''
    return
  }
  const s = Number(trimmed)
  if (Number.isFinite(s)) {
    startFromFrame.value = String(Math.max(0, Math.round(s * FPS)))
  }
}

const targetFrameHint = computed(() => {
  const trimmed = targetFrame.value.trim()
  if (!trimmed) return ''
  const f = Number(trimmed)
  return Number.isFinite(f) ? `≈ ${frameToMmSsDec(f, FPS)}` : ''
})

const offsetHint = computed(() => {
  const trimmed = frameOffset.value.trim()
  if (!trimmed) return ''
  const o = Number(trimmed)
  if (!Number.isFinite(o) || o === 0) return ''
  const sec = o / FPS
  return `≈ ${sec > 0 ? '+' : ''}${sec.toFixed(2)}s`
})

const startFrameHint = computed(() => {
  const trimmed = startFromFrame.value.trim()
  if (!trimmed) return ''
  const f = Number(trimmed)
  return Number.isFinite(f) ? `≈ ${frameToMmSsDec(f, FPS)}` : ''
})

async function onApplyCalibrate(): Promise<void> {
  const payload: { frame?: number; offset?: number } = {}
  if (targetFrame.value.trim() !== '') {
    const f = Number(targetFrame.value)
    if (Number.isFinite(f)) payload.frame = Math.trunc(f)
  }
  if (frameOffset.value.trim() !== '') {
    const o = Number(frameOffset.value)
    if (Number.isFinite(o)) payload.offset = Math.trunc(o)
  }
  if (payload.frame == null && payload.offset == null) {
    pushToast('warn', '请输入目标帧号/秒数，或相对偏移')
    return
  }
  calibrating.value = true
  try {
    await api.calibrateClock(payload)
    pushToast('success', '帧号校准已应用')
    frameOffset.value = ''
  } catch (err) {
    pushToast('error', `校准失败: ${err instanceof Error ? err.message : ''}`)
  } finally {
    calibrating.value = false
  }
}

async function onStartFromFrame(): Promise<void> {
  const raw = startFromFrame.value.trim()
  const f = raw ? Number(raw) : undefined
  await runStart(Number.isFinite(f) ? Math.trunc(f!) : undefined)
  emit('started')
}

// ---- Temporary Card Bind ----
const previewLoaded = ref(false)
const previewError = ref(false)
const previewUrl = ref('')
const imgRef = ref<HTMLImageElement | null>(null)
const unitName = ref(referencedUnits.value[0] || '')
const bindingBusy = ref(false)

// 在预览图上点的位置：画面比例（0~1），发给后端；显示用的点也按比例放
const pickedPt = ref<{ rx: number; ry: number } | null>(null)

interface BindResult {
  index?: number
  count?: number
  own_score?: number
  other_score?: number | null
  other_index?: number | null
  similar?: boolean
}
// 上次绑卡的结果（toast 会消失，这里一直显示）
const lastBind = ref<{ text: string; warn: string } | null>(null)

function fmtScore(s: number | null | undefined): string {
  return s == null ? '-' : s.toFixed(2)
}

const bindingList = computed(() => Object.keys(runtime.custom_bindings))

function refreshPreview(): void {
  previewLoaded.value = false
  previewError.value = false
  pickedPt.value = null
  previewUrl.value = api.cardPreviewUrl()
}

function onImgLoad(): void {
  if (!imgRef.value) return
  previewLoaded.value = true
  previewError.value = false
}

function onImgError(): void {
  previewLoaded.value = false
  previewError.value = true
}

function onPickCard(ev: MouseEvent): void {
  if (!previewLoaded.value || !imgRef.value) return
  const rect = imgRef.value.getBoundingClientRect()
  if (rect.width <= 0 || rect.height <= 0) return
  pickedPt.value = {
    rx: Math.max(0, Math.min(1, (ev.clientX - rect.left) / rect.width)),
    ry: Math.max(0, Math.min(1, (ev.clientY - rect.top) / rect.height)),
  }
}

async function onBind(): Promise<void> {
  const unit = unitName.value.trim()
  const pt = pickedPt.value
  if (!unit) {
    pushToast('warn', '请填写或选择要绑定的单位名称')
    return
  }
  if (!pt) {
    pushToast('warn', '请先在游戏截图上点一下要绑定的待部署卡')
    return
  }
  bindingBusy.value = true
  try {
    const res = (await api.bindCard({ unit, rx: pt.rx, ry: pt.ry })) as BindResult
    const where = res.index && res.count ? `（从左数第 ${res.index} 张，共 ${res.count} 张）` : ''
    let detail = `点中那张 ${fmtScore(res.own_score)}`
    if (res.other_score != null) {
      detail += `，别的卡最像的是第 ${res.other_index} 张 ${fmtScore(res.other_score)}`
    }
    let warn = ''
    if (res.similar) {
      warn =
        `第 ${res.other_index} 张卡和它也很像：如果那张就是同一个单位（比如两张一样的召唤物）可以不管，` +
        '不是的话换个时机重新抓图再绑'
    }
    lastBind.value = { text: `${unit}${where}：${detail}`, warn }
    pushToast(warn ? 'warn' : 'success', warn ? `已绑定 ${unit}，但${warn}` : `已绑定临时模板: ${unit}${where}`)
    await refreshFullState(true)
  } catch (err) {
    pushToast('error', `绑卡失败: ${err instanceof Error ? err.message : ''}`)
  } finally {
    bindingBusy.value = false
  }
}

async function onUnbind(unit: string): Promise<void> {
  bindingBusy.value = true
  try {
    await api.unbindCard(unit)
    pushToast('info', `已解除绑定: ${unit}`)
    await refreshFullState(true)
  } catch (err) {
    pushToast('error', `解绑失败: ${err instanceof Error ? err.message : ''}`)
  } finally {
    bindingBusy.value = false
  }
}
</script>

<template>
  <section class="paper-card px-5 py-4 space-y-5">
    <!-- Part 1: Frame Calibration & Mid-run Start -->
    <div class="space-y-3">
      <div class="flex flex-wrap items-baseline justify-between gap-2">
        <div>
          <h3 class="text-[15px] font-semibold text-[#33424a]">帧号校准 & 中途起跑</h3>
        </div>
        <span class="text-[12.5px] text-[#8ba09b] font-mono tabular">
          当前帧 <b class="text-[#2e8f7e]">{{ runtime.clock.frame }}</b>
          <span class="ml-1 text-[#9cb0aa]">(≈ {{ frameToMmSsDec(runtime.clock.frame) }})</span>
          · <span class="font-sans">{{ clockModeLabel(axis.settings.clock_mode) }}</span>
        </span>
      </div>

      <div class="grid grid-cols-1 lg:grid-cols-2 gap-4">
        <!-- Absolute Frame <-> Seconds + Offset Calibration -->
        <div class="space-y-1.5">
          <div class="flex items-center justify-between text-[12px] text-[#8ba09b]">
            <span>帧号校准</span>
            <span class="font-mono text-[11.5px] text-[#2e8f7e] tabular">
              <template v-if="targetFrameHint">{{ targetFrameHint }}</template>
              <template v-if="targetFrameHint && offsetHint"> · </template>
              <template v-if="offsetHint">偏移 {{ offsetHint }}</template>
            </span>
          </div>
          <div class="flex flex-wrap sm:flex-nowrap items-center gap-2">
            <div class="flex items-center gap-1.5 flex-1 min-w-[110px]">
              <input
                :value="targetFrame"
                type="number"
                class="paper-input w-full font-mono text-right tabular"
                placeholder="目标帧"
                @input="onTargetFrameInput"
                @keyup.enter="onApplyCalibrate"
              />
              <span class="text-[12px] text-[#8ba09b] shrink-0">帧</span>
            </div>
            <div class="flex items-center gap-1.5 w-[104px] shrink-0">
              <input
                :value="targetSeconds"
                type="number"
                step="0.1"
                class="paper-input w-full font-mono text-right tabular"
                placeholder="秒数"
                @input="onTargetSecondsInput"
                @keyup.enter="onApplyCalibrate"
              />
              <span class="text-[12px] text-[#8ba09b] shrink-0">秒</span>
            </div>
            <input
              v-model="frameOffset"
              type="number"
              class="paper-input w-[88px] shrink-0 font-mono text-right tabular"
              placeholder="±偏移"
              title="相对帧号偏移（例如 +15 或 -10）"
              @keyup.enter="onApplyCalibrate"
            />
            <button
              type="button"
              class="btn-soft shrink-0"
              :disabled="calibrating"
              @click="onApplyCalibrate"
            >
              校准
            </button>
          </div>
        </div>

        <!-- Mid-run Start (Frame <-> Seconds) -->
        <div class="space-y-1.5">
          <div class="flex items-center justify-between text-[12px] text-[#8ba09b]">
            <span>中途起跑（留空从当前帧起跑）</span>
            <span v-if="startFrameHint" class="font-mono text-[11.5px] text-[#2e8f7e] tabular">
              {{ startFrameHint }}
            </span>
          </div>
          <div class="flex flex-wrap sm:flex-nowrap items-center gap-2">
            <div class="flex items-center gap-1.5 flex-1 min-w-[110px]">
              <input
                :value="startFromFrame"
                type="number"
                min="0"
                class="paper-input w-full font-mono text-right tabular"
                placeholder="起始帧"
                @input="onStartFrameInput"
                @keyup.enter="onStartFromFrame"
              />
              <span class="text-[12px] text-[#8ba09b] shrink-0">帧</span>
            </div>
            <div class="flex items-center gap-1.5 w-[108px] shrink-0">
              <input
                :value="startFromSeconds"
                type="number"
                min="0"
                step="0.1"
                class="paper-input w-full font-mono text-right tabular"
                placeholder="起始秒"
                @input="onStartSecondsInput"
                @keyup.enter="onStartFromFrame"
              />
              <span class="text-[12px] text-[#8ba09b] shrink-0">秒</span>
            </div>
            <button type="button" class="btn-main shrink-0" @click="onStartFromFrame">
              中途起跑
            </button>
          </div>
        </div>
      </div>
    </div>

    <!-- Part 2: Temporary Card Binding -->
    <div class="space-y-3 pt-4 border-t border-[#e2eae7]">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h3 class="text-[15px] font-semibold text-[#33424a]">临时截图绑卡</h3>
        </div>
        <button type="button" class="btn-soft" @click="refreshPreview">
          抓取游戏最新画面
        </button>
      </div>

      <div class="grid grid-cols-1 lg:grid-cols-3 gap-4 items-start">
        <!-- Preview Area -->
        <div class="lg:col-span-2 space-y-1.5">
          <div class="flex items-center justify-between text-[12px] text-[#8ba09b]">
            <span>在战斗画面上点一下要绑定的待部署卡（最好先暂停）</span>
            <span v-if="pickedPt" class="text-[#2e8f7e]">已选位置</span>
          </div>

          <div
            class="rounded-xl bg-[#f4f7f6] min-h-[200px] flex items-center justify-center overflow-hidden select-none p-2"
          >
            <div
              v-if="previewUrl && !previewError"
              class="relative inline-block max-w-full cursor-crosshair"
              @mousedown.prevent
              @click="onPickCard"
            >
              <img
                ref="imgRef"
                :src="previewUrl"
                alt="游戏画面预览"
                draggable="false"
                class="block max-w-full max-h-[340px] object-contain rounded"
                @load="onImgLoad"
                @error="onImgError"
              />
              <div
                v-if="pickedPt"
                class="absolute w-3 h-3 -ml-1.5 -mt-1.5 rounded-full border-2 border-white bg-[#4fb3a0] pointer-events-none"
                :style="{ left: `${pickedPt.rx * 100}%`, top: `${pickedPt.ry * 100}%` }"
              />
            </div>

            <div v-else-if="previewError" class="py-10 px-4 text-center text-[12.5px] text-[#c96f6f]">
              无法获取游戏画面截图，请确认游戏窗口已打开后再点击「抓取游戏最新画面」
            </div>

            <div v-else class="py-10 px-4 text-center text-[12.5px] text-[#8ba09b]">
              点击右上角「抓取游戏最新画面」，再点要绑定的卡
            </div>
          </div>
        </div>

        <!-- Bind Controls + Bound List -->
        <div class="space-y-3">
          <div class="space-y-2">
            <label class="flex flex-col gap-1">
              <span class="text-[12px] text-[#8ba09b]">目标单位名称</span>
              <input
                v-model="unitName"
                list="axis-units-datalist"
                type="text"
                class="paper-input"
                placeholder="如: 桃金娘 / 缪尔赛思流形"
              />
              <datalist id="axis-units-datalist">
                <option v-for="u in referencedUnits" :key="u" :value="u" />
              </datalist>
            </label>

            <div v-if="referencedUnits.length > 0" class="flex flex-wrap gap-x-2.5 gap-y-1 text-[12px]">
              <button
                v-for="u in referencedUnits"
                :key="u"
                type="button"
                class="bg-transparent border-0 p-0 cursor-pointer transition-colors"
                :class="unitName === u ? 'text-[#2e8f7e] font-semibold' : 'text-[#8ba09b] hover:text-[#33424a]'"
                @click="unitName = u"
              >
                {{ u }}
              </button>
            </div>

            <button
              type="button"
              class="btn-main w-full"
              :disabled="bindingBusy || !pickedPt"
              @click="onBind"
            >
              绑定点中的卡
            </button>

            <div v-if="lastBind" class="text-[12px] leading-relaxed space-y-0.5">
              <div class="text-[#5f7470]">{{ lastBind.text }}</div>
              <div class="text-[#8ba09b]">分数 0.78 以上就算找得到这张卡</div>
              <div v-if="lastBind.warn" class="text-[#c9893f]">{{ lastBind.warn }}</div>
            </div>
          </div>

          <div class="pt-3 border-t border-[#e2eae7] space-y-1.5">
            <div class="text-[12px] text-[#8ba09b]">已绑定临时模板 ({{ bindingList.length }})</div>
            <div v-if="bindingList.length === 0" class="text-[12px] text-[#aabbb6]">暂无自定义绑定</div>
            <div v-else class="divide-y divide-[#e2eae7]">
              <div
                v-for="u in bindingList"
                :key="u"
                class="py-1.5 flex items-center justify-between text-[13px]"
              >
                <span class="text-[#33424a] truncate">{{ u }}</span>
                <button
                  type="button"
                  class="text-[12px] text-[#c96f6f] hover:underline bg-transparent border-0 cursor-pointer"
                  :disabled="bindingBusy"
                  @click="onUnbind(u)"
                >
                  解绑
                </button>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>
  </section>
</template>
