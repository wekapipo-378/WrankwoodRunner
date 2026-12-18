<script setup lang="ts">
import { computed, reactive, ref } from 'vue'
import { useWwrStore } from '../stores/wwrStore'
import { actionKindLabel, frameToTimecode } from '../utils/format'
import type { AxisAction } from '../types/wwr'

const { axis, runtime, selectedActionId } = useWwrStore()

const DRAWABLE = new Set(['deploy', 'skill', 'retreat'])

const view = ref<'merged' | 'lanes'>('merged')
const span = ref(900)
const zoomOptions = [
  { value: 450, label: '15 秒' },
  { value: 900, label: '30 秒' },
  { value: 1800, label: '60 秒' },
]
const hidden = reactive<Record<string, boolean>>({})

type NodeStatus = 'wait' | 'cur' | 'done' | 'fail'

interface DrawItem {
  no: number
  action: AxisAction
  status: NodeStatus
  laneKey: string
  laneName: string
  label: string
  subLabel: string
  detail: string
}

function laneKeyOf(a: AxisAction): string {
  const unit = (a.unit || '').trim()
  if (unit) return unit
  const pos = (a.pos || '').trim().toUpperCase()
  return pos ? `${pos} 格` : '未填单位'
}

function statusOf(a: AxisAction): NodeStatus {
  const r = runtime.results[a.id]
  if (r?.status === 'failed') return 'fail'
  if (r?.status === 'ok') return 'done'
  if (runtime.current_action_id === a.id || r?.status === 'running') return 'cur'
  return 'wait'
}

const items = computed<DrawItem[]>(() => {
  const list: DrawItem[] = []
  axis.value.actions.forEach((a, idx) => {
    if (!DRAWABLE.has(a.kind)) return
    const st = statusOf(a)
    const key = laneKeyOf(a)
    const unit = (a.unit || '').trim()
    const op = actionKindLabel(a.kind)
    const name = unit || key
    let suffix = ''
    if (st === 'done') suffix = ' ✓'
    if (st === 'fail') {
      const r = runtime.results[a.id]
      const late = r?.actual_frame != null ? r.actual_frame - a.frame : null
      suffix = late != null && late > 0 ? ` ✕ 晚 ${late} 帧` : ' ✕'
    }
    list.push({
      no: idx + 1,
      action: a,
      status: st,
      laneKey: key,
      laneName: key,
      label: `#${idx + 1} ${op} ${name}${suffix}`,
      subLabel: `#${idx + 1} ${op}`,
      detail: `#${idx + 1} ${op} ${name}`,
    })
  })
  return list
})

const laneKeys = computed(() => {
  const seen = new Set<string>()
  const out: string[] = []
  for (const it of items.value) {
    if (!seen.has(it.laneKey)) {
      seen.add(it.laneKey)
      out.push(it.laneKey)
    }
  }
  return out
})

const visibleLanes = computed(() => laneKeys.value.filter((k) => !hidden[k]))

function toggleLane(key: string): void {
  hidden[key] = !hidden[key]
}

function showAllLanes(): void {
  laneKeys.value.forEach((k) => {
    hidden[k] = false
  })
}

const endFrame = computed(() => {
  const maxAction = axis.value.actions.reduce((m, a) => Math.max(m, a.frame), 0)
  return Math.max(1800, maxAction + 60)
})

const frame = computed(() => runtime.clock.frame)
const startFrame = computed(() => {
  const s = span.value
  return Math.max(-s * 0.03, Math.min(endFrame.value - s, frame.value - s * 0.2))
})

function pct(f: number): number {
  return ((f - startFrame.value) / span.value) * 100
}
function px(f: number): string {
  return `${pct(f)}%`
}
function inView(f: number): boolean {
  const p = pct(f)
  return p >= -5 && p <= 105
}

const ticks = computed(() => {
  const s = span.value
  const step = s > 1200 ? 60 : 30
  const major = s > 1200 ? 300 : 150
  const out: Array<{ x: string; h: string; label: string }> = []
  const first = Math.max(0, Math.ceil(startFrame.value / step) * step)
  for (let f = first; f <= startFrame.value + s; f += step) {
    const isMajor = f % major === 0
    out.push({
      x: px(f),
      h: isMajor ? '12px' : '6px',
      label: isMajor ? `${f} · ${frameToTimecode(f)}` : '',
    })
  }
  return out
})

const playX = computed(() => px(frame.value))

function colorOf(st: NodeStatus): string {
  switch (st) {
    case 'done':
      return '#5FB3BF'
    case 'cur':
      return '#E8B54A'
    case 'fail':
      return '#E0435F'
    default:
      return '#8A7A80'
  }
}

function markStyle(it: DrawItem) {
  const st = it.status
  const color = colorOf(st)
  const selected = selectedActionId.value === it.action.id
  const ring = st === 'cur' || selected ? '5px' : '0'
  return {
    left: px(it.action.frame),
    color,
    fill: st === 'done' || st === 'fail' ? color : '#120D14',
    radius: it.action.kind === 'deploy' ? '50%' : '0',
    rotate: it.action.kind === 'skill' ? '45deg' : '0deg',
    ring,
    labelColor: st === 'wait' ? '#9C8F93' : color,
  }
}

function labelWidth(text: string): number {
  let n = 0
  for (const ch of text) n += ch.charCodeAt(0) > 255 ? 12 : 7
  return n
}

// 总时间线：节点标签自动错行，不叠在一起
const mergedLayout = computed(() => {
  const ends: number[] = []
  const marks: Array<Record<string, unknown>> = []
  let rows = 1
  for (const it of items.value) {
    if (!inView(it.action.frame)) continue
    const p = pct(it.action.frame)
    const w = 26 + labelWidth(it.label)
    let row = ends.findIndex((e) => e < p - 1)
    if (row < 0) row = ends.length < 4 ? ends.length : ends.indexOf(Math.min(...ends))
    ends[row] = p + (w / 1000) * 100
    rows = Math.max(rows, row + 1)
    const st = markStyle(it)
    marks.push({
      ...it,
      ...st,
      aria: `${it.detail} 目标帧 ${it.action.frame}`,
      x: px(it.action.frame),
      top: `${8 + row * 26}px`,
      ltop: `${7 + row * 26}px`,
    })
  }
  return { marks, height: `${rows * 26 + 14}px` }
})

// 分轨：每个单位一行，标签太挤只写序号
const laneLayout = computed(() => {
  return visibleLanes.value.map((key) => {
    const list = items.value.filter((it) => it.laneKey === key)
    const marks: Array<Record<string, unknown>> = []
    let prevEnd = -Infinity
    for (const it of list) {
      if (!inView(it.action.frame)) continue
      const p = pct(it.action.frame)
      const fullW = (labelWidth(it.subLabel) / 1000) * 100
      const showFull = p - prevEnd > fullW + 1
      const label = showFull ? it.subLabel : `#${it.no}`
      prevEnd = p + (showFull ? fullW : (labelWidth(label) / 1000) * 100)
      const st = markStyle(it)
      marks.push({
        ...it,
        ...st,
        aria: `${it.detail} 目标帧 ${it.action.frame} 状态 ${it.status}`,
        x: px(it.action.frame),
        label,
      })
    }
    const firstUnit = (list[0]?.action.unit || '').trim()
    const ch = (firstUnit || key.replace(/\s*格$/, '') || '?').slice(0, 1)
    return { key, name: key, ch, marks }
  })
})

function pickAction(id: string): void {
  selectedActionId.value = selectedActionId.value === id ? null : id
}

const hasAny = computed(() => items.value.length > 0)
</script>

<template>
  <section class="velvet-card flex flex-col min-w-0">
    <div class="flex flex-wrap justify-between items-center gap-x-5 gap-y-2 px-4 py-2">
      <h2 class="m-0 flex items-baseline gap-2.5">
        <span class="serif text-[20px] leading-none">时间线</span>
      </h2>
      <div class="flex flex-wrap items-center gap-x-4 gap-y-2 text-[12px] text-[#9C8F93]">
        <span class="flex items-center gap-1.5">
          <span class="box-border w-[10px] h-[10px] rounded-full border-2 border-[#9C8F93]" />部署
        </span>
        <span class="flex items-center gap-1.5">
          <span class="box-border w-[9px] h-[9px] rotate-45 border-2 border-[#9C8F93]" />技能
        </span>
        <span class="flex items-center gap-1.5">
          <span class="box-border w-[10px] h-[10px] border-2 border-[#9C8F93]" />撤退
        </span>
        <span class="flex gap-1 ml-2">
          <button
            v-for="v in [
              { id: 'merged' as const, label: '总时间线' },
              { id: 'lanes' as const, label: '按单位分轨' },
            ]"
            :key="v.id"
            type="button"
            class="min-h-[28px] px-3 text-[12px] border cursor-pointer"
            :class="
              view === v.id
                ? 'bg-[#2A1E24] text-[#EDE6E3] border-[#6A5058]'
                : 'bg-transparent text-[#9C8F93] border-[#3A2A30] hover:text-[#EDE6E3]'
            "
            :aria-pressed="view === v.id"
            @click="view = v.id"
          >
            {{ v.label }}
          </button>
        </span>
        <span class="flex gap-1">
          <button
            v-for="z in zoomOptions"
            :key="z.value"
            type="button"
            class="min-h-[28px] px-2.5 text-[12px] border cursor-pointer num"
            :class="
              span === z.value
                ? 'bg-[#2A1E24] text-[#EDE6E3] border-[#6A5058]'
                : 'bg-transparent text-[#9C8F93] border-[#3A2A30] hover:text-[#EDE6E3]'
            "
            :aria-pressed="span === z.value"
            @click="span = z.value"
          >
            {{ z.label }}
          </button>
        </span>
      </div>
    </div>

    <!-- 分轨时的单位多选 -->
    <div
      v-if="view === 'lanes' && laneKeys.length > 0"
      class="flex flex-wrap items-center gap-1.5 px-4 pb-3 text-[13px]"
    >
      <span class="text-[#9C8F93] mr-1">显示哪些单位</span>
      <button
        v-for="k in laneKeys"
        :key="k"
        type="button"
        class="min-h-[32px] px-3 text-[13px] border cursor-pointer"
        :class="
          !hidden[k]
            ? 'bg-[#2A1E24] text-[#EDE6E3] border-[#6A5058]'
            : 'bg-transparent text-[#9C8F93] border-[#3A2A30]'
        "
        :aria-pressed="!hidden[k]"
        @click="toggleLane(k)"
      >
        {{ k }}
      </button>
      <button
        type="button"
        class="min-h-[32px] px-2.5 text-[12px] bg-transparent border-0 text-[#9C8F93] underline underline-offset-[3px] cursor-pointer hover:text-[#EDE6E3]"
        @click="showAllLanes"
      >
        全部显示
      </button>
    </div>

    <div class="flex border-t border-[#3A2A30]">
      <!-- 左侧轨道名 -->
      <div class="flex-none w-[120px] border-r border-[#3A2A30] flex flex-col">
        <div class="h-[42px] border-b border-[#2A1F25]" />
        <template v-if="view === 'merged'">
          <div
            class="flex flex-col justify-center gap-0.5 px-3"
            :style="{ height: mergedLayout.height }"
          >
            <span class="text-[13px]">全部动作</span>
            <span class="num text-[11px] text-[#9C8F93]">{{ items.length }} 个</span>
          </div>
        </template>
        <template v-else>
          <div
            v-if="visibleLanes.length === 0"
            class="h-[56px] flex items-center px-3 text-[12px] text-[#9C8F93]"
          >
            没选单位
          </div>
          <div
            v-for="ln in laneLayout"
            :key="ln.key"
            class="h-[46px] border-b border-[#2A1F25] flex items-center gap-2.5 px-3"
          >
            <span
              class="w-7 h-7 flex-none bg-[#2A1E24] flex items-center justify-center serif text-[14px] text-[#C9B9BE]"
            >
              {{ ln.ch }}
            </span>
            <span class="text-[13px] whitespace-nowrap overflow-hidden text-ellipsis">{{ ln.name }}</span>
          </div>
        </template>
      </div>

      <!-- 右侧轨道 -->
      <div class="flex-1 min-w-0 relative overflow-hidden">
        <!-- 播放头标签单独一行 -->
        <div class="h-[18px] border-b border-[#2A1F25]/60" />
        <!-- 时间刻度 -->
        <div class="relative h-[24px] border-b border-[#2A1F25]">
          <template v-for="k in ticks" :key="k.x">
            <div
              class="absolute bottom-0 w-px bg-[#4A3940]"
              :style="{ left: k.x, height: k.h }"
            />
            <span
              v-if="k.label"
              class="num absolute top-1 ml-[5px] text-[11px] text-[#9C8F93] whitespace-nowrap"
              :style="{ left: k.x }"
            >
              {{ k.label }}
            </span>
          </template>
        </div>

        <!-- 总时间线 -->
        <template v-if="view === 'merged'">
          <div v-if="!hasAny" class="h-[44px] flex items-center px-4 text-[12px] text-[#9C8F93]">
            当前轴没有可画的动作
          </div>
          <div v-else class="relative" :style="{ height: mergedLayout.height }">
            <template v-for="m in mergedLayout.marks" :key="(m.no as number)">
              <button
                type="button"
                :aria-label="String(m.aria)"
                :title="String(m.aria)"
                class="absolute w-[14px] h-[14px] -ml-[7px] p-0 cursor-pointer"
                :style="{
                  left: m.x as string,
                  top: m.top as string,
                  border: `2px solid ${m.color}`,
                  background: m.fill as string,
                  borderRadius: m.radius as string,
                  transform: `rotate(${m.rotate})`,
                  boxShadow: `0 0 0 ${m.ring} rgba(232,181,74,.35)`,
                }"
                @click.stop="pickAction((m as any).action.id)"
              />
              <span
                class="absolute ml-3 text-[12px] leading-4 whitespace-nowrap pointer-events-none"
                :style="{ left: m.x as string, top: m.ltop as string, color: m.labelColor as string }"
              >
                {{ m.label }}
              </span>
            </template>
          </div>
        </template>

        <!-- 分轨 -->
        <template v-else>
          <div v-if="visibleLanes.length === 0" class="h-[44px]" />
          <div
            v-for="ln in laneLayout"
            :key="ln.key"
            class="relative h-[46px] border-b border-[#2A1F25]"
          >
            <template v-for="m in ln.marks" :key="(m.no as number)">
              <button
                type="button"
                :aria-label="String(m.aria)"
                :title="String(m.aria)"
                class="absolute w-[14px] h-[14px] -ml-[7px] p-0 cursor-pointer"
                :style="{
                  left: m.x as string,
                  top: '9px',
                  border: `2px solid ${m.color}`,
                  background: m.fill as string,
                  borderRadius: m.radius as string,
                  transform: `rotate(${m.rotate})`,
                  boxShadow: `0 0 0 ${m.ring} rgba(232,181,74,.35)`,
                }"
                @click.stop="pickAction((m as any).action.id)"
              />
              <span
                class="num absolute top-[27px] -ml-[7px] text-[11px] whitespace-nowrap pointer-events-none"
                :style="{ left: m.x as string, color: m.labelColor as string }"
              >
                {{ m.label }}
              </span>
            </template>
          </div>
        </template>

        <!-- 红色播放头 -->
        <div
          class="absolute left-0 top-0 bottom-0 w-[2px] -ml-px bg-[#E0435F] pointer-events-none"
          :style="{ left: playX }"
        />
        <span
          class="num absolute top-[2px] ml-1 px-1.5 py-px bg-[#E0435F] text-[#0D0A0E] text-[11px] leading-[14px] font-medium pointer-events-none"
          :style="{ left: playX }"
        >
          {{ frame }}
        </span>
      </div>
    </div>
  </section>
</template>
