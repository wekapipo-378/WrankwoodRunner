<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { Copy, SlidersHorizontal, Trash2, X } from 'lucide-vue-next'
import {
  addAction,
  clearResults,
  duplicateAction,
  removeAction,
  scheduleAxisSync,
  sortActionsByFrame,
  useWwrStore,
} from '../stores/wwrStore'
import {
  ACTION_KIND_OPTIONS,
  CONDITION_PRESETS,
  directionDisplay,
} from '../utils/format'
import type { ActionKind, ActionRuntimeResult, AxisAction, Direction } from '../types/wwr'

const { axis, runtime, selectedActionId, dirty } = useWwrStore()

// 0.2.0 先不开放执行条件（when）；以后放开改成 true
const CONDITIONS_ENABLED = false

type PopupMenuState =
  | { type: 'kind'; actionId: string; top: number; left: number }
  | { type: 'dir'; actionId: string; top: number; left: number }
  | null

const popup = ref<PopupMenuState>(null)
const expandedIds = reactive<Record<string, boolean>>({})

const hasResults = computed(() => Object.keys(runtime.results).length > 0)

const progressText = computed(() => {
  const total = axis.value.actions.length
  const done = axis.value.actions.filter((a) => runtime.results[a.id]?.status === 'ok').length
  return `${done}/${total}`
})

const popupAction = computed<AxisAction | null>(() => {
  if (!popup.value) return null
  return axis.value.actions.find((a) => a.id === popup.value?.actionId) ?? null
})

function selectRow(id: string): void {
  selectedActionId.value = id
}

function onEdit(): void {
  scheduleAxisSync()
}

function closePopup(): void {
  popup.value = null
}

function computeAnchoredPos(
  el: HTMLElement,
  menuW: number,
  menuH: number,
  alignRight = false,
): { top: number; left: number } {
  const rect = el.getBoundingClientRect()
  const vw = window.innerWidth
  const vh = window.innerHeight
  let top = rect.bottom + 6
  if (top + menuH > vh - 12 && rect.top - menuH - 6 > 12) {
    top = rect.top - menuH - 6
  }
  let left = alignRight ? rect.right - menuW : rect.left
  left = Math.max(10, Math.min(vw - menuW - 10, left))
  return { top, left }
}

function toggleKindMenu(action: AxisAction, ev: MouseEvent): void {
  ev.stopPropagation()
  selectRow(action.id)
  if (popup.value?.type === 'kind' && popup.value.actionId === action.id) {
    popup.value = null
    return
  }
  const pos = computeAnchoredPos(ev.currentTarget as HTMLElement, 224, 248, false)
  popup.value = { type: 'kind', actionId: action.id, ...pos }
}

function toggleDirMenu(action: AxisAction, ev: MouseEvent): void {
  ev.stopPropagation()
  selectRow(action.id)
  if (popup.value?.type === 'dir' && popup.value.actionId === action.id) {
    popup.value = null
    return
  }
  const pos = computeAnchoredPos(ev.currentTarget as HTMLElement, 148, 152, true)
  popup.value = { type: 'dir', actionId: action.id, ...pos }
}

function chooseKind(action: AxisAction, kind: ActionKind): void {
  action.kind = kind
  if (kind === 'rate') {
    action.rate_mode = action.rate_mode || 'auto'
    if (action.rate_mode === 'manual' && action.rate_percent == null) {
      action.rate_percent = 50
    }
    action.dir = null
  } else if (kind === 'speed') {
    action.speed = action.speed ?? 2
    action.dir = null
    action.rate_mode = null
    action.rate_percent = null
  } else if (kind === 'deploy') {
    action.dir = action.dir || 'right'
    action.rate_mode = null
    action.rate_percent = null
  } else {
    action.dir = null
    action.rate_mode = null
    action.rate_percent = null
  }
  closePopup()
  scheduleAxisSync()
}

function setSpeed(action: AxisAction, speed: number): void {
  selectRow(action.id)
  action.speed = speed === 1 ? 1 : 2
  scheduleAxisSync()
}

function chooseDir(action: AxisAction, dir: Direction | null): void {
  action.dir = dir
  closePopup()
  scheduleAxisSync()
}

function toggleRateMode(action: AxisAction): void {
  selectRow(action.id)
  if (action.rate_mode === 'manual') {
    action.rate_mode = 'auto'
    action.rate_percent = null
  } else {
    action.rate_mode = 'manual'
    if (action.rate_percent == null || !Number.isFinite(action.rate_percent)) {
      action.rate_percent = 50
    }
  }
  scheduleAxisSync()
}

function onRatePercentInput(action: AxisAction, ev: Event): void {
  const raw = (ev.target as HTMLInputElement).value.trim()
  if (!raw) {
    action.rate_percent = null
  } else {
    const n = Number(raw)
    if (Number.isFinite(n)) action.rate_percent = n
  }
  scheduleAxisSync()
}

function toggleExpand(actionId: string, focusField?: 'when' | 'frame_end'): void {
  selectRow(actionId)
  const next = !expandedIds[actionId]
  if (focusField) {
    expandedIds[actionId] = true
    void nextTick(() => {
      const target = document.getElementById(`detail-${focusField}-${actionId}`)
      if (target instanceof HTMLInputElement) {
        target.focus()
        target.select()
      }
    })
  } else {
    expandedIds[actionId] = next
  }
}

/** 只有关掉「默认选中部署区」时，技能 / 撤退才会提前选中对象，才用得上这个标注 */
function canMarkLateSpawn(action: AxisAction): boolean {
  return !axis.value.settings.deploy_area_first && (action.kind === 'skill' || action.kind === 'retreat')
}

function hasExtraConfig(action: AxisAction): boolean {
  return (
    (canMarkLateSpawn(action) && action.late_spawn) ||
    action.frame_end != null ||
    Boolean(action.when && action.when.trim()) ||
    Boolean(action.alias && action.alias.trim())
  )
}

function onFrameEndInput(action: AxisAction, ev: Event): void {
  const raw = (ev.target as HTMLInputElement).value.trim()
  if (!raw) {
    action.frame_end = null
  } else {
    const n = Number(raw)
    if (Number.isFinite(n)) action.frame_end = Math.max(0, Math.trunc(n))
  }
  scheduleAxisSync()
}

function onPosInput(action: AxisAction, ev: Event): void {
  const raw = (ev.target as HTMLInputElement).value.trim().toUpperCase()
  action.pos = raw || null
  scheduleAxisSync()
}

function onAliasInput(action: AxisAction, ev: Event): void {
  const raw = (ev.target as HTMLInputElement).value
  action.alias = raw.trim() ? raw : null
  scheduleAxisSync()
}

function onWhenInput(action: AxisAction, ev: Event): void {
  const raw = (ev.target as HTMLInputElement).value
  action.when = raw.trim() ? raw : null
  scheduleAxisSync()
}

function applyPreset(action: AxisAction, expr: string): void {
  action.when = expr || null
  scheduleAxisSync()
}

function kindMeta(kind: string) {
  return (
    ACTION_KIND_OPTIONS.find((k) => k.value === kind) ?? {
      value: kind as ActionKind,
      label: kind,
      short: kind,
      desc: '',
      color: 'text-[#9C8F93]',
    }
  )
}

function getResult(actionId: string): ActionRuntimeResult | undefined {
  return runtime.results[actionId]
}

function isRowExecuting(actionId: string): boolean {
  if (runtime.current_action_id === actionId) return true
  return getResult(actionId)?.status === 'running'
}

function rowStatusDisplay(actionId: string): { text: string; cls: string; title: string } | null {
  const r = getResult(actionId)
  if (runtime.current_action_id === actionId || r?.status === 'running') {
    return { text: '执行中', cls: 'text-[#E8B54A] font-medium', title: r?.note || '正在执行' }
  }
  if (!r || r.status === 'pending') {
    return null
  }
  if (r.status === 'ok') {
    const suffix = r.actual_frame != null ? ` @${r.actual_frame}` : ''
    return { text: `✓${suffix}`, cls: 'text-[#5FB3BF] font-mono tabular', title: r.note || '执行成功' }
  }
  if (r.status === 'failed') {
    return { text: '✕', cls: 'text-[#E0435F] font-semibold', title: r.note || '执行失败' }
  }
  if (r.status === 'skipped') {
    return { text: '跳过', cls: 'text-[#9C8F93]', title: r.note || '已跳过' }
  }
  return { text: r.status, cls: 'text-[#9C8F93]', title: r.note || '' }
}

function onGlobalKeydown(ev: KeyboardEvent): void {
  if (ev.key === 'Escape' && popup.value) {
    closePopup()
  }
}

function onGlobalClick(): void {
  if (popup.value) closePopup()
}

onMounted(() => {
  window.addEventListener('click', onGlobalClick)
  window.addEventListener('keydown', onGlobalKeydown)
  window.addEventListener('scroll', closePopup, true)
  window.addEventListener('resize', closePopup)
})

onBeforeUnmount(() => {
  window.removeEventListener('click', onGlobalClick)
  window.removeEventListener('keydown', onGlobalKeydown)
  window.removeEventListener('scroll', closePopup, true)
  window.removeEventListener('resize', closePopup)
})
</script>

<template>
  <section class="velvet-card px-4 pb-4 pt-0 min-w-0">
    <div class="flex flex-wrap items-center justify-between gap-2 px-1 pt-3 pb-3 border-b border-[#3A2A30]">
      <div class="flex items-baseline gap-2.5 min-w-0">
        <h2 class="m-0 flex items-baseline gap-2.5">
          <span class="serif text-[20px] leading-none">动作</span>
        </h2>
        <span class="num text-[13px] text-[#9C8F93]">{{ progressText }}</span>
        <span v-if="dirty" class="text-[12px] text-[#E8B54A]">未保存</span>
      </div>

      <div class="flex items-center gap-1.5 shrink-0">
        <button
          type="button"
          class="min-h-[34px] px-3 bg-transparent text-[#EDE6E3] border border-[#6A5058] text-[13px] cursor-pointer hover:bg-[#1E1520] transition-colors"
          title="在选中行后添加动作（帧号默认 +30）"
          @click="addAction(true)"
        >
          + 添加
        </button>
        <button
          type="button"
          class="min-h-[34px] px-3 bg-transparent text-[#EDE6E3] border border-[#3A2A30] text-[13px] cursor-pointer hover:bg-[#1E1520] transition-colors"
          title="按帧号升序排列"
          @click="sortActionsByFrame"
        >
          排序
        </button>
        <button
          type="button"
          class="min-h-[34px] px-3 bg-transparent text-[#9C8F93] border border-[#3A2A30] text-[13px] cursor-pointer hover:bg-[#1E1520] transition-colors disabled:opacity-40 disabled:cursor-not-allowed"
          :disabled="!hasResults"
          title="清空本次运行状态标记"
          @click="clearResults"
        >
          清空结果
        </button>
      </div>
    </div>

    <!-- Zero-overflow 7-Column Adaptive Table -->
    <table class="t w-full table-fixed border-collapse !text-[13px] border-t-0">
      <colgroup>
        <col class="w-8" />
        <col class="w-[78px]" />
        <col class="w-[62px]" />
        <col class="w-[38%]" />
        <col />
        <col class="w-[62px]" />
        <col class="w-[82px]" />
      </colgroup>
      <thead>
        <tr class="tw text-[12px] text-[#5FB3BF] font-normal tracking-[0.08em] select-none">
          <th class="py-2 px-1 text-center font-normal border-b border-[#5FB3BF]" title="启用">启</th>
          <th class="py-2 px-1.5 text-right font-normal border-b border-[#5FB3BF]">帧号</th>
          <th class="py-2 px-1.5 text-left font-normal border-b border-[#5FB3BF]">操作</th>
          <th class="py-2 px-1.5 text-left font-normal border-b border-[#5FB3BF]">目标</th>
          <th class="py-2 px-1.5 text-left font-normal border-b border-[#5FB3BF]">备注</th>
          <th class="py-2 px-1.5 text-right font-normal border-b border-[#5FB3BF]">状态</th>
          <th class="py-2 px-1 text-right font-normal border-b border-[#5FB3BF]" />
        </tr>
      </thead>

      <tbody>
        <template v-for="action in axis.actions" :key="action.id">
          <tr
            class="group transition-colors"
            :class="[
              expandedIds[action.id] ? 'border-b-0' : 'border-b border-dashed border-[#33252B] last:border-b-0',
              isRowExecuting(action.id)
                ? 'bg-[#2A2119]/80'
                : selectedActionId === action.id
                  ? 'bg-[#1E1520]'
                  : 'hover:bg-[#1A1219]',
              !action.enabled ? 'opacity-45' : '',
            ]"
            @click="selectRow(action.id)"
          >
            <!-- 1. Enabled -->
            <td class="py-2 px-1 text-center align-middle">
              <input
                v-model="action.enabled"
                type="checkbox"
                class="w-3.5 h-3.5 accent-[#5FB3BF] cursor-pointer align-middle"
                @change="onEdit"
              />
            </td>

            <!-- 2. Frame (+ subtle ~frame_end indicator) -->
            <td class="py-1.5 px-1 align-middle">
              <input
                v-model.number="action.frame"
                type="number"
                min="0"
                class="cell-input font-mono font-semibold text-[#5FB3BF] text-right tabular"
                @input="onEdit"
              />
              <button
                v-if="action.frame_end != null"
                type="button"
                class="block w-full text-right pr-1.5 -mt-0.5 font-mono text-[11px] leading-tight text-[#9C8F93] hover:text-[#5FB3BF] bg-transparent border-0 cursor-pointer tabular"
                title="点击编辑截止帧"
                @click.stop="toggleExpand(action.id, 'frame_end')"
              >
                ~{{ action.frame_end }}
              </button>
            </td>

            <!-- 3. Action Kind (Pure colored bold text, custom popup menu) -->
            <td class="py-1.5 px-1 align-middle">
              <button
                type="button"
                class="w-full text-left px-1.5 py-1  font-semibold text-[13px] bg-transparent border-0 hover:bg-[#2A1E24] transition-colors cursor-pointer whitespace-nowrap"
                :class="kindMeta(action.kind).color"
                title="点击切换操作类型"
                @click="toggleKindMenu(action, $event)"
              >
                {{ kindMeta(action.kind).label }}
              </button>
            </td>

            <!-- 4. Smart Target Column (zero native select, zero empty dashes) -->
            <td class="py-1.5 px-1 align-middle">
              <!-- deploy: unit + pos + crosshair direction -->
              <div v-if="action.kind === 'deploy'" class="flex items-center gap-1 min-w-0">
                <input
                  v-model="action.unit"
                  class="cell-input flex-1 min-w-0"
                  placeholder="单位名"
                  @input="onEdit"
                />
                <input
                  :value="action.pos ?? ''"
                  class="cell-input w-[46px] shrink-0 font-mono uppercase text-center text-[#EDE6E3]"
                  placeholder="坐标"
                  title="部署坐标（如 D2，也可展开右侧地图点击格子填入）"
                  @input="onPosInput(action, $event)"
                />
                <button
                  type="button"
                  class="shrink-0 px-1.5 py-1  text-[12.5px] font-medium bg-transparent border-0 hover:bg-[#2A1E24] transition-colors cursor-pointer whitespace-nowrap"
                  :class="action.dir ? 'text-[#EDE6E3]' : 'text-[#7A6A70]'"
                  title="点击打开十字方向选择器"
                  @click="toggleDirMenu(action, $event)"
                >
                  {{ directionDisplay(action.dir) }}
                </button>
              </div>

              <!-- skill / retreat: unit + optional pos -->
              <div
                v-else-if="action.kind === 'skill' || action.kind === 'retreat'"
                class="flex items-center gap-1 min-w-0"
              >
                <input
                  v-model="action.unit"
                  class="cell-input flex-1 min-w-0"
                  placeholder="单位名"
                  @input="onEdit"
                />
                <input
                  :value="action.pos ?? ''"
                  class="cell-input w-[54px] shrink-0 font-mono uppercase text-center text-[#EDE6E3]"
                  placeholder="自动"
                  title="坐标（留空则自动查找场上单位）"
                  @input="onPosInput(action, $event)"
                />
              </div>

              <!-- speed: 1X / 2X 两个按钮 -->
              <div v-else-if="action.kind === 'speed'" class="flex items-center gap-1">
                <button
                  v-for="s in [1, 2]"
                  :key="s"
                  type="button"
                  class="px-1.5 py-0.5  text-[12.5px] font-medium border-0 transition-colors cursor-pointer whitespace-nowrap"
                  :class="(action.speed ?? 2) === s
                    ? 'text-[#0D0A0E] bg-[#5FB3BF]'
                    : 'text-[#5FB3BF] bg-[#173036]/70 hover:bg-[#1F3B41]'"
                  :title="`切到 ${s} 倍速`"
                  @click.stop="setSpeed(action, s)"
                >
                  {{ s }}X
                </button>
              </div>

              <!-- rate: one-click toggle Auto / Manual % (ZERO native select) -->
              <div v-else-if="action.kind === 'rate'" class="flex items-center gap-1.5 min-w-0">
                <template v-if="action.rate_mode === 'manual'">
                  <button
                    type="button"
                    class="shrink-0 px-1.5 py-0.5  text-[12.5px] font-medium text-[#5FB3BF] bg-[#173036]/75 hover:bg-[#1F3B41] border-0 transition-colors cursor-pointer whitespace-nowrap"
                    title="点击切回自动回费"
                    @click.stop="toggleRateMode(action)"
                  >
                    手动
                  </button>
                  <div class="inline-flex items-center">
                    <input
                      :value="action.rate_percent ?? ''"
                      type="number"
                      step="1"
                      placeholder="50"
                      class="cell-input w-14 font-mono text-right tabular text-[#EDE6E3]"
                      @input="onRatePercentInput(action, $event)"
                    />
                    <span class="text-[12px] text-[#9C8F93] font-mono select-none -ml-0.5">%</span>
                  </div>
                </template>
                <button
                  v-else
                  type="button"
                  class="px-1.5 py-0.5  text-[12.5px] font-medium text-[#5FB3BF] hover:bg-[#173036]/75 bg-transparent border-0 transition-colors cursor-pointer whitespace-nowrap"
                  title="点击切换为手动回费百分比"
                  @click.stop="toggleRateMode(action)"
                >
                  自动回费
                </button>
              </div>

              <!-- pause -->
              <span
                v-else-if="action.kind === 'pause'"
                class="block px-1.5 text-[12.5px] text-[#9C8F93] truncate"
              >
                停在此帧，等待手动恢复
              </span>

              <!-- noop -->
              <span v-else class="block px-1.5 text-[12.5px] text-[#8A7A80] truncate">
                占位记录
              </span>
            </td>

            <!-- 5. Note (+ gentle inline amber `when` preview) -->
            <td class="py-1.5 px-1 align-middle">
              <div class="flex items-center gap-1.5 min-w-0">
                <button
                  v-if="action.when"
                  type="button"
                  class="shrink-0 max-w-[55%] truncate text-[11.5px] font-mono text-[#E8B54A] hover:text-[#8f6416] bg-transparent border-0 p-0 cursor-pointer"
                  :title="`执行条件：${action.when}（点击编辑）`"
                  @click.stop="toggleExpand(action.id, 'when')"
                >
                  当 {{ action.when }}
                </button>
                <input
                  v-model="action.note"
                  class="cell-input flex-1 min-w-0 text-[#C9B9BE]"
                  placeholder="备注"
                  @input="onEdit"
                />
              </div>
            </td>

            <!-- 6. Runtime Status (pending is blank) -->
            <td class="py-1.5 px-1.5 text-right text-[12px] whitespace-nowrap align-middle">
              <span
                v-if="rowStatusDisplay(action.id)"
                :class="rowStatusDisplay(action.id)!.cls"
                :title="rowStatusDisplay(action.id)!.title"
              >
                {{ rowStatusDisplay(action.id)!.text }}
              </span>
            </td>

            <!-- 7. Light Row Actions (never clipped) -->
            <td class="py-1.5 px-1 text-right align-middle">
              <div
                class="inline-flex items-center justify-end gap-0.5 transition-opacity"
                :class="
                  expandedIds[action.id] || selectedActionId === action.id || hasExtraConfig(action)
                    ? 'opacity-100'
                    : 'opacity-35 group-hover:opacity-100'
                "
              >
                <button
                  type="button"
                  class="p-1 transition-colors cursor-pointer bg-transparent border-0"
                  :class="
                    expandedIds[action.id]
                      ? 'text-[#5FB3BF] bg-[#173036]'
                      : hasExtraConfig(action)
                        ? 'text-[#E8B54A] hover:bg-[#2A2119]'
                        : 'text-[#9C8F93] hover:text-[#5FB3BF] hover:bg-[#2A1E24]'
                  "
                  title="展开编辑简称、截止帧与执行条件"
                  @click.stop="toggleExpand(action.id)"
                >
                  <SlidersHorizontal class="w-3.5 h-3.5" />
                </button>
                <button
                  type="button"
                  class="p-1 text-[#9C8F93] hover:text-[#5FB3BF] hover:bg-[#2A1E24] transition-colors cursor-pointer bg-transparent border-0"
                  title="复制此行"
                  @click.stop="duplicateAction(action.id)"
                >
                  <Copy class="w-3.5 h-3.5" />
                </button>
                <button
                  type="button"
                  class="p-1 text-[#9C8F93] hover:text-[#E0435F] hover:bg-[#2A1218] transition-colors cursor-pointer bg-transparent border-0"
                  title="删除此行"
                  @click.stop="removeAction(action.id)"
                >
                  <Trash2 class="w-3.5 h-3.5" />
                </button>
              </div>
            </td>
          </tr>

          <!-- Smooth Expandable Inline Sub-row: frame_end & when condition + presets -->
          <tr
            v-if="expandedIds[action.id]"
            class="border-b border-[#3A2A30] bg-[#1A1219]/90"
            @click="selectRow(action.id)"
          >
            <td colspan="7" class="px-4 py-2.5">
              <div class="space-y-2">
                <div class="flex flex-wrap items-center gap-x-5 gap-y-2">
                  <!-- alias (deploy only) -->
                  <div v-if="action.kind === 'deploy'" class="flex items-center gap-2">
                    <span class="text-[12px] text-[#9C8F93] shrink-0">简称</span>
                    <input
                      :id="`detail-alias-${action.id}`"
                      :value="action.alias ?? ''"
                      type="text"
                      placeholder="可留空"
                      class="paper-input w-28 py-1 px-2 text-[12.5px]"
                      @input="onAliasInput(action, $event)"
                    />
                  </div>

                  <!-- frame_end -->
                  <div class="flex items-center gap-2">
                    <span class="text-[12px] text-[#9C8F93] shrink-0">截止帧</span>
                    <input
                      :id="`detail-frame_end-${action.id}`"
                      :value="action.frame_end ?? ''"
                      type="number"
                      min="0"
                      placeholder="单帧"
                      class="paper-input w-20 py-1 px-2 font-mono text-right text-[12.5px] tabular"
                      @input="onFrameEndInput(action, $event)"
                    />
                  </div>

                  <!-- late_spawn (skill / retreat, deploy_area_first off) -->
                  <label
                    v-if="canMarkLateSpawn(action)"
                    class="flex items-center gap-2 cursor-pointer"
                    title="勾上后，这个动作到了目标帧才去选中对象"
                  >
                    <input
                      :id="`detail-late_spawn-${action.id}`"
                      v-model="action.late_spawn"
                      type="checkbox"
                      @change="scheduleAxisSync()"
                    />
                    <span class="text-[12px] text-[#EDE6E3] shrink-0">目标帧才出现</span>
                  </label>

                  <!-- when expression -->
                  <div v-if="CONDITIONS_ENABLED" class="flex items-center gap-2 flex-1 min-w-[220px]">
                    <span class="text-[12px] text-[#9C8F93] shrink-0">执行条件</span>
                    <div class="relative flex-1 min-w-0 flex items-center">
                      <input
                        :id="`detail-when-${action.id}`"
                        :value="action.when ?? ''"
                        type="text"
                        placeholder="留空无条件，如 hp_cur < 100 或 cost >= 15"
                        class="paper-input w-full py-1 px-2.5 pr-7 font-mono text-[12px] text-[#E8B54A]"
                        @input="onWhenInput(action, $event)"
                      />
                      <button
                        v-if="action.when"
                        type="button"
                        class="absolute right-1.5 p-0.5 text-[#9C8F93] hover:text-[#E0435F] bg-transparent border-0 cursor-pointer"
                        title="清空条件"
                        @click="applyPreset(action, '')"
                      >
                        <X class="w-3.5 h-3.5" />
                      </button>
                    </div>
                  </div>
                </div>

                <!-- Quick Presets -->
                <div v-if="CONDITIONS_ENABLED" class="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11.5px]">
                  <button
                    v-for="p in CONDITION_PRESETS"
                    :key="p.expr"
                    type="button"
                    class="bg-transparent border-0 p-0 cursor-pointer transition-colors"
                    :class="
                      action.when === p.expr
                        ? 'text-[#5FB3BF] font-semibold'
                        : 'text-[#C9B9BE] hover:text-[#5FB3BF]'
                    "
                    :title="p.expr"
                    @click="applyPreset(action, p.expr)"
                  >
                    {{ p.label }}
                  </button>
                </div>
              </div>
            </td>
          </tr>
        </template>

        <!-- Empty State -->
        <tr v-if="axis.actions.length === 0">
          <td colspan="7" class="py-12 text-center text-[#9C8F93]">
            <p class="text-[13px] mb-3">当前轴还没有动作</p>
            <button type="button" class="btn-soft text-[13px]" @click="addAction(false)">
              + 添加第一条动作
            </button>
          </td>
        </tr>
      </tbody>
    </table>

    <!-- Floating Popups (Teleported to body so never clipped by card/table) -->
    <Teleport to="body">
      <!-- Action Kind Popup Menu -->
      <div
        v-if="popup?.type === 'kind' && popupAction"
        class="fixed z-50 w-[224px] bg-[#17111A] shadow-popover border border-[#3A2A30] p-1.5 space-y-0.5"
        :style="{ top: `${popup.top}px`, left: `${popup.left}px` }"
        @click.stop
      >
        <button
          v-for="opt in ACTION_KIND_OPTIONS"
          :key="opt.value"
          type="button"
          class="w-full text-left px-2.5 py-1.5  flex items-baseline justify-between gap-2 transition-colors border-0 cursor-pointer"
          :class="
            popupAction.kind === opt.value
              ? 'bg-[#173036]/75'
              : 'bg-transparent hover:bg-[#2A1E24]'
          "
          @click="chooseKind(popupAction, opt.value)"
        >
          <span class="text-[13px] font-semibold shrink-0" :class="opt.color">
            {{ opt.label }}
          </span>
          <span class="text-[11px] text-[#9C8F93] truncate">{{ opt.desc }}</span>
        </button>
      </div>

      <!-- Crosshair Direction Picker (↑ / ← 无 → / ↓) -->
      <div
        v-if="popup?.type === 'dir' && popupAction"
        class="fixed z-50 w-[148px] bg-[#17111A] shadow-popover border border-[#3A2A30] p-2"
        :style="{ top: `${popup.top}px`, left: `${popup.left}px` }"
        @click.stop
      >
        <div class="grid grid-cols-3 gap-1">
          <span />
          <button
            type="button"
            class="h-10  text-[13px] font-medium border-0 cursor-pointer transition-colors flex flex-col items-center justify-center leading-none gap-0.5"
            :class="
              popupAction.dir === 'up'
                ? 'bg-[#173036] text-[#5FB3BF] font-semibold'
                : 'bg-[#120D14] text-[#EDE6E3] hover:bg-[#173036]/60'
            "
            @click="chooseDir(popupAction, 'up')"
          >
            <span>↑</span>
            <span class="text-[10px] text-[#9C8F93]">上</span>
          </button>
          <span />

          <button
            type="button"
            class="h-10  text-[13px] font-medium border-0 cursor-pointer transition-colors flex flex-col items-center justify-center leading-none gap-0.5"
            :class="
              popupAction.dir === 'left'
                ? 'bg-[#173036] text-[#5FB3BF] font-semibold'
                : 'bg-[#120D14] text-[#EDE6E3] hover:bg-[#173036]/60'
            "
            @click="chooseDir(popupAction, 'left')"
          >
            <span>←</span>
            <span class="text-[10px] text-[#9C8F93]">左</span>
          </button>

          <button
            type="button"
            class="h-10  text-[12px] font-medium border-0 cursor-pointer transition-colors flex items-center justify-center"
            :class="
              popupAction.dir == null
                ? 'bg-[#173036] text-[#5FB3BF] font-semibold'
                : 'bg-transparent text-[#9C8F93] hover:bg-[#2A1E24]'
            "
            title="不指定朝向"
            @click="chooseDir(popupAction, null)"
          >
            无
          </button>

          <button
            type="button"
            class="h-10  text-[13px] font-medium border-0 cursor-pointer transition-colors flex flex-col items-center justify-center leading-none gap-0.5"
            :class="
              popupAction.dir === 'right'
                ? 'bg-[#173036] text-[#5FB3BF] font-semibold'
                : 'bg-[#120D14] text-[#EDE6E3] hover:bg-[#173036]/60'
            "
            @click="chooseDir(popupAction, 'right')"
          >
            <span>→</span>
            <span class="text-[10px] text-[#9C8F93]">右</span>
          </button>

          <span />
          <button
            type="button"
            class="h-10  text-[13px] font-medium border-0 cursor-pointer transition-colors flex flex-col items-center justify-center leading-none gap-0.5"
            :class="
              popupAction.dir === 'down'
                ? 'bg-[#173036] text-[#5FB3BF] font-semibold'
                : 'bg-[#120D14] text-[#EDE6E3] hover:bg-[#173036]/60'
            "
            @click="chooseDir(popupAction, 'down')"
          >
            <span>↓</span>
            <span class="text-[10px] text-[#9C8F93]">下</span>
          </button>
          <span />
        </div>
      </div>
    </Teleport>
  </section>
</template>
