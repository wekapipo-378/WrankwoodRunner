<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import ExecuteStatusCard from './components/ExecuteStatusCard.vue'
import TimelinePanel from './components/TimelinePanel.vue'
import UsageGuideCard from './components/UsageGuideCard.vue'
import AxisEditorPanel from './components/AxisEditorPanel.vue'
import TacticalMapCanvas from './components/TacticalMapCanvas.vue'
import EventLogStream from './components/EventLogStream.vue'
import AxisFilesCard from './components/AxisFilesCard.vue'
import AiImportCard from './components/AiImportCard.vue'
import AxisSettingsCard from './components/AxisSettingsCard.vue'
import AutoRestartCard from './components/AutoRestartCard.vue'
import FrameOverlayCard from './components/FrameOverlayCard.vue'
import ForegroundCard from './components/ForegroundCard.vue'
import CalibrateAndBindCard from './components/CalibrateAndBindCard.vue'
import SystemTabPanel from './components/SystemTabPanel.vue'
import {
  dismissToast,
  disposeWwrStore,
  initWwrStore,
  saveCurrentAxis,
  useWwrStore,
} from './stores/wwrStore'

type PageId = 'run' | 'library' | 'axis' | 'system'

const page = ref<PageId>('run')

const { health, wsStatus, busy, dirty, syncPending, runtime, axis, toasts } = useWwrStore()

const NAV: Array<{ id: PageId; key: string; label: string }> = [
  { id: 'run', key: 'A', label: '执行' },
  { id: 'library', key: 'B', label: '轴库' },
  { id: 'axis', key: 'C', label: '轴设置' },
  { id: 'system', key: 'D', label: '系统' },
]

const wsIndicator = computed(() => {
  if (wsStatus.value === 'open') {
    return { label: '服务在线', dot: 'bg-[#5FB3BF]', text: 'text-[#EDE6E3]' }
  }
  if (wsStatus.value === 'connecting') {
    return { label: '连接中', dot: 'bg-[#E8B54A]', text: 'text-[#9C8F93]' }
  }
  return { label: '已断开', dot: 'bg-[#E0435F]', text: 'text-[#E0435F]' }
})

const stamp = computed(() => {
  if (runtime.recording) return { text: '● 录轴中', color: '#E0435F' }
  if (runtime.running && runtime.manual_paused) return { text: '‖ 已暂停', color: '#E8B54A' }
  if (runtime.running) return { text: '● 执行中', color: '#E0435F' }
  if (runtime.clock.in_battle) return { text: '● 战内观测', color: '#5FB3BF' }
  return { text: '待机', color: '#9C8F93' }
})

function goStartFrom(): void {
  page.value = 'system'
  void nextTick(() => window.scrollTo({ top: 0 }))
}

function onKeyDown(ev: KeyboardEvent): void {
  if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === 's') {
    ev.preventDefault()
    void saveCurrentAxis()
  }
}

function toastBorderClass(level: 'info' | 'success' | 'warn' | 'error'): string {
  switch (level) {
    case 'success':
      return 'border-[#2B464C] text-[#5FB3BF]'
    case 'warn':
      return 'border-[#4A3C20] text-[#E8B54A]'
    case 'error':
      return 'border-[#5A2230] text-[#E0435F]'
    default:
      return 'border-[#3A2A30] text-[#EDE6E3]'
  }
}

function toastDotClass(level: 'info' | 'success' | 'warn' | 'error'): string {
  switch (level) {
    case 'success':
      return 'bg-[#5FB3BF]'
    case 'warn':
      return 'bg-[#E8B54A]'
    case 'error':
      return 'bg-[#E0435F]'
    default:
      return 'bg-[#9C8F93]'
  }
}

onMounted(() => {
  initWwrStore()
  window.addEventListener('keydown', onKeyDown)
})

onBeforeUnmount(() => {
  window.removeEventListener('keydown', onKeyDown)
  disposeWwrStore()
})
</script>

<template>
  <div class="min-h-screen bg-[#0D0A0E] text-[#EDE6E3] flex flex-col">
    <!-- 顶栏 -->
    <header class="flex flex-wrap items-center gap-x-6 gap-y-3 px-6 py-3.5 border-b border-[#3A2A30]">
      <div class="flex items-center gap-3.5">
        <img
          src="/logo.png"
          alt="WrankwoodRunner"
          class="w-10 h-10 object-cover border border-[#3A2A30] select-none"
        />
        <div class="flex flex-col gap-0.5">
          <span class="display font-black text-[22px] tracking-[0.02em] leading-none">WrankwoodRunner</span>
          <span class="tw text-[12px] tracking-[0.14em] text-[#5FB3BF]">WWR · 0.2.0 · 帧级轴执行器</span>
        </div>
      </div>

      <div class="flex-1" />

      <div class="flex flex-wrap items-center gap-2 text-[13px]">
        <span class="flex items-center gap-2 px-3 py-[7px] border border-[#3A2A30]" :class="wsIndicator.text">
          <span class="dot" :class="wsIndicator.dot" />
          <span>{{ wsIndicator.label }}</span>
        </span>

        <span
          class="flex items-center gap-2 px-3 py-[7px] border border-[#3A2A30]"
          :class="runtime.game_window_found ? 'text-[#EDE6E3]' : 'text-[#9C8F93]'"
        >
          <span class="dot" :class="runtime.game_window_found ? 'bg-[#5FB3BF]' : 'bg-[#4A3940]'" />
          <span>{{ runtime.game_window_found ? '游戏窗口已连' : '未见游戏窗口' }}</span>
        </span>

        <span
          v-if="health"
          class="flex items-center gap-2 px-3 py-[7px] border border-[#3A2A30]"
          :class="health.admin ? 'text-[#EDE6E3]' : 'text-[#E8B54A]'"
          :title="health.admin ? '后端已以管理员权限运行（支持触控注入）' : '当前为普通权限，触控注入可能被系统拦截'"
        >
          <span class="dot" :class="health.admin ? 'bg-[#5FB3BF]' : 'bg-[#E8B54A]'" />
          <span>{{ health.admin ? '管理员' : '非管理员' }}</span>
        </span>

        <button
          type="button"
          class="min-h-[36px] px-3.5 flex items-center gap-2 bg-transparent border border-[#6A5058] text-[#EDE6E3] text-[13px] cursor-pointer hover:bg-[#1E1520] transition-colors disabled:opacity-45 disabled:cursor-not-allowed"
          :disabled="busy"
          title="保存当前轴"
          @click="saveCurrentAxis()"
        >
          <span v-if="dirty" class="dot bg-[#E8B54A]" />
          <span>{{ syncPending ? '同步中' : '保存' }}</span>
        </button>

        <span class="stamp" :style="{ color: stamp.color }">{{ stamp.text }}</span>
      </div>
    </header>

    <div class="flex-1 flex flex-wrap items-stretch">
      <!-- 左侧导航 -->
      <nav
        aria-label="功能"
        class="flex-[1_1_200px] max-w-[220px] border-r border-[#3A2A30] px-3 py-[18px] flex flex-col gap-0.5"
      >
        <button
          v-for="n in NAV"
          :key="n.id"
          type="button"
          class="flex items-center gap-3.5 min-h-[52px] px-3 text-left border-0 border-l-[3px] cursor-pointer transition-colors"
          :class="
            page === n.id
              ? 'bg-[#1E1520] border-l-[#E0435F]'
              : 'bg-transparent border-l-transparent hover:bg-[#151017]'
          "
          :aria-current="page === n.id ? 'page' : undefined"
          @click="page = n.id"
        >
          <span class="tw w-3.5 text-[13px]" :class="page === n.id ? 'text-[#E0435F]' : 'text-[#5FB3BF]'">
            {{ n.key }}
          </span>
          <span class="text-[15px] leading-tight">{{ n.label }}</span>
        </button>

        <div class="tw mt-auto pt-3.5 px-3 pb-0.5 border-t border-dashed border-[#3A2A30] text-[12px] leading-[1.9] text-[#9C8F93]">
          <div>当前轴</div>
          <div class="text-[#EDE6E3] !font-sans text-[13px] truncate">{{ axis.meta.name || '未命名轴' }}</div>
          <div>
            {{ axis.actions.length }} 个动作<template v-if="axis.meta.stage_code"> · {{ axis.meta.stage_code }}</template>
          </div>
        </div>
      </nav>

      <!-- 主区 -->
      <main class="flex-[999_1_640px] min-w-0 px-6 pt-4 pb-6 flex flex-col gap-4">
        <!-- A 执行 -->
        <template v-if="page === 'run'">
          <ExecuteStatusCard @start-from="goStartFrom" />
          <TimelinePanel />
          <div class="flex flex-wrap gap-4 items-start min-w-0">
            <AxisEditorPanel class="flex-[999_1_380px] min-w-0" />
            <TacticalMapCanvas class="flex-[1_1_300px] min-w-0" />
          </div>
          <EventLogStream />
          <UsageGuideCard />
        </template>

        <!-- B 轴库 -->
        <div v-else-if="page === 'library'" class="max-w-[960px] w-full flex flex-col gap-5">
          <div class="flex flex-col gap-1">
            <h1 class="serif text-[32px] leading-tight m-0">轴库</h1>
          </div>
          <AxisFilesCard @loaded="page = 'run'" />
          <AiImportCard @loaded="page = 'run'" />
        </div>

        <!-- C 轴设置 -->
        <div v-else-if="page === 'axis'" class="max-w-[960px] w-full flex flex-col gap-5">
          <AxisSettingsCard />
          <AutoRestartCard />
        </div>

        <!-- D 系统 -->
        <div v-else class="max-w-[960px] w-full flex flex-col gap-5">
          <CalibrateAndBindCard @started="page = 'run'" />
          <section class="velvet-card flex flex-col">
            <div class="px-[18px] pt-4 pb-2.5 flex flex-col gap-0.5">
              <h1 class="serif text-[30px] leading-tight m-0">系统</h1>
            </div>
            <div class="grid grid-cols-[repeat(auto-fit,minmax(260px,1fr))] border-t border-[#3A2A30]">
              <ForegroundCard />
              <FrameOverlayCard />
              <SystemTabPanel />
            </div>
          </section>
        </div>
      </main>
    </div>

    <!-- 浮动提示 -->
    <div class="fixed top-4 left-1/2 -translate-x-1/2 z-50 flex flex-col items-center gap-2 pointer-events-none">
      <div
        v-for="t in toasts"
        :key="t.id"
        class="pointer-events-auto bg-[#17111A] border shadow-popover px-4 py-2 text-[13px] flex items-center gap-2 max-w-md cursor-pointer"
        :class="toastBorderClass(t.level)"
        @click="dismissToast(t.id)"
      >
        <span class="dot shrink-0" :class="toastDotClass(t.level)" />
        <span class="leading-snug break-all">{{ t.message }}</span>
      </div>
    </div>
  </div>
</template>
