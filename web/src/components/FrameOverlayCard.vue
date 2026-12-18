<script setup lang="ts">
import { onMounted, ref } from 'vue'

import { api, type FrameOverlayConfig } from '../api/client'
import { pushToast } from '../stores/wwrStore'

// 帧数浮窗：显示开关、字号、透明度、三项信息开关、贴在哪个角（F7 也能开关）
const cfg = ref<FrameOverlayConfig>({
  enabled: false,
  font_px: 22,
  alpha: 0.85,
  show_frame: true,
  show_time: true,
  show_log: true,
  corner: 'top_left',
})
const loading = ref(false)
const saving = ref(false)

async function load(): Promise<void> {
  loading.value = true
  try {
    cfg.value = await api.getFrameOverlay()
  } catch {
    // 服务没起时静默：用默认值显示
  } finally {
    loading.value = false
  }
}

async function save(patch: Partial<FrameOverlayConfig> = {}): Promise<void> {
  saving.value = true
  try {
    cfg.value = await api.putFrameOverlay({
      ...cfg.value,
      ...patch,
      font_px: Number(cfg.value.font_px),
      alpha: Number(cfg.value.alpha),
    })
  } catch (err) {
    pushToast('error', `浮窗设置保存失败：${err instanceof Error ? err.message : String(err)}`)
    await load()
  } finally {
    saving.value = false
  }
}

onMounted(load)

const items: Array<{ key: 'show_frame' | 'show_time' | 'show_log'; label: string }> = [
  { key: 'show_frame', label: '当前帧' },
  { key: 'show_time', label: '时间' },
  { key: 'show_log', label: '运行日志' },
]

const corners: Array<{ value: FrameOverlayConfig['corner']; label: string }> = [
  { value: 'top_left', label: '左上' },
  { value: 'top_right', label: '右上' },
  { value: 'bottom_left', label: '左下' },
  { value: 'bottom_right', label: '右下' },
]

function toggleItem(key: 'show_frame' | 'show_time' | 'show_log'): void {
  if (loading.value || saving.value) return
  cfg.value[key] = !cfg.value[key]
  void save()
}

function pickCorner(corner: FrameOverlayConfig['corner']): void {
  if (cfg.value.corner === corner) return
  cfg.value.corner = corner
  void save()
}

function stepFont(delta: number): void {
  const next = Math.max(10, Math.min(64, Number(cfg.value.font_px) + delta))
  if (next === cfg.value.font_px) return
  cfg.value.font_px = next
  void save()
}

</script>

<template>
  <div class="px-[18px] py-3.5 border-b border-dashed border-[#33252B] md:border-b-0 md:border-r flex flex-col gap-2.5">
    <div class="flex justify-between items-center gap-2.5">
      <span class="text-[15px]">帧数浮窗</span>
      <label class="switch">
        <input
          v-model="cfg.enabled"
          type="checkbox"
          :disabled="loading || saving"
          aria-label="帧数浮窗"
          @change="save()"
        />
        <span class="slider" />
      </label>
    </div>

    <!-- 显示开关 -->
    <div class="flex flex-wrap gap-1.5 transition-opacity" :class="cfg.enabled ? 'opacity-100' : 'opacity-45'">
      <button
        v-for="it in items"
        :key="it.key"
        type="button"
        class="px-2.5 py-1.5 text-[13px] border cursor-pointer transition-colors disabled:opacity-45"
        :class="
          cfg[it.key]
            ? 'border-[#5FB3BF] text-[#5FB3BF] bg-transparent'
            : 'border-[#4C3A41] text-[#9C8F93] bg-transparent hover:text-[#EDE6E3]'
        "
        :aria-pressed="cfg[it.key]"
        :disabled="loading || saving"
        @click="toggleItem(it.key)"
      >
        {{ it.label }}
      </button>
    </div>

    <!-- 位置 -->
    <div class="flex flex-col gap-1.5 text-[13px] text-[#9C8F93] transition-opacity" :class="cfg.enabled ? 'opacity-100' : 'opacity-45'">
      位置
      <div class="flex">
        <button
          v-for="c in corners"
          :key="c.value"
          type="button"
          class="flex-1 min-h-[34px] text-[13px] border -ml-px first:ml-0 cursor-pointer transition-colors disabled:opacity-45"
          :class="
            cfg.corner === c.value
              ? 'bg-[#2A1E24] text-[#EDE6E3] border-[#6A5058] relative z-10'
              : 'bg-transparent text-[#9C8F93] border-[#3A2A30] hover:text-[#EDE6E3]'
          "
          :aria-pressed="cfg.corner === c.value"
          :disabled="loading || saving"
          @click="pickCorner(c.value)"
        >
          {{ c.label }}
        </button>
      </div>
    </div>

    <!-- 字号 -->
    <div class="flex items-center justify-between gap-2 text-[13px] text-[#9C8F93] transition-opacity" :class="cfg.enabled ? 'opacity-100' : 'opacity-45'">
      <span>字号</span>
      <div class="flex items-center gap-1.5">
        <button
          type="button"
          class="w-8 h-8 bg-transparent border border-[#4C3A41] text-[#EDE6E3] text-[16px] cursor-pointer disabled:opacity-45"
          aria-label="字号减小"
          :disabled="loading || saving || cfg.font_px <= 10"
          @click="stepFont(-1)"
        >
          −
        </button>
        <span class="num min-w-[28px] text-center text-[#EDE6E3]">{{ cfg.font_px }}</span>
        <button
          type="button"
          class="w-8 h-8 bg-transparent border border-[#4C3A41] text-[#EDE6E3] text-[16px] cursor-pointer disabled:opacity-45"
          aria-label="字号增大"
          :disabled="loading || saving || cfg.font_px >= 64"
          @click="stepFont(1)"
        >
          +
        </button>
      </div>
    </div>

    <!-- 透明度 -->
    <div class="flex items-center justify-between gap-2 text-[13px] text-[#9C8F93] transition-opacity" :class="cfg.enabled ? 'opacity-100' : 'opacity-45'">
      <span>透明度</span>
      <div class="flex items-center gap-2">
        <input
          v-model.number="cfg.alpha"
          type="range"
          min="0.15"
          max="1"
          step="0.05"
          class="w-28 accent-[#E0435F] cursor-pointer"
          :disabled="loading || saving"
          aria-label="透明度"
          @change="save()"
        />
        <span class="num text-[12.5px] text-[#EDE6E3] min-w-[40px] text-right">
          {{ Math.round(cfg.alpha * 100) }}%
        </span>
      </div>
    </div>
  </div>
</template>
