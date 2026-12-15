<script setup lang="ts">
import { onMounted, ref } from 'vue'

import { api, type FrameOverlayConfig } from '../api/client'
import { pushToast } from '../stores/wwrStore'

// 帧数浮窗：显示开关、字号、透明度、四项信息开关、贴在哪个角（F7 也能开关）
const cfg = ref<FrameOverlayConfig>({
  enabled: false,
  font_px: 22,
  alpha: 0.85,
  show_frame: true,
  show_phase: true,
  show_speed: true,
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

const items: Array<{ key: 'show_frame' | 'show_phase' | 'show_speed' | 'show_log'; label: string }> = [
  { key: 'show_frame', label: '当前帧' },
  { key: 'show_phase', label: '相位' },
  { key: 'show_speed', label: '倍速' },
  { key: 'show_log', label: '运行日志' },
]

const corners: Array<{ value: FrameOverlayConfig['corner']; label: string }> = [
  { value: 'top_left', label: '左上' },
  { value: 'top_right', label: '右上' },
  { value: 'bottom_left', label: '左下' },
  { value: 'bottom_right', label: '右下' },
]
</script>

<template>
  <section class="paper-card px-5 py-4 space-y-3">
    <div class="flex items-center justify-between">
      <h3 class="text-[15px] font-semibold text-[#33424a]">帧数浮窗</h3>
      <label class="switch">
        <input
          v-model="cfg.enabled"
          type="checkbox"
          :disabled="loading || saving"
          @change="save()"
        />
        <span class="slider" />
      </label>
    </div>

    <label class="flex items-center justify-between gap-3">
      <span class="text-[13.5px] font-medium text-[#33424a]">位置</span>
      <select
        v-model="cfg.corner"
        class="paper-select w-24"
        :disabled="loading || saving"
        @change="save()"
      >
        <option v-for="c in corners" :key="c.value" :value="c.value">{{ c.label }}</option>
      </select>
    </label>

    <label class="flex items-center justify-between gap-3">
      <span class="text-[13.5px] font-medium text-[#33424a]">字号</span>
      <input
        v-model.number="cfg.font_px"
        type="number"
        min="10"
        max="64"
        step="1"
        class="paper-input font-mono w-24 text-right"
        :disabled="loading || saving"
        @change="save()"
      />
    </label>

    <label class="flex items-center justify-between gap-3">
      <span class="text-[13.5px] font-medium text-[#33424a]">透明度</span>
      <div class="flex items-center gap-2">
        <input
          v-model.number="cfg.alpha"
          type="range"
          min="0.15"
          max="1"
          step="0.05"
          class="w-32"
          :disabled="loading || saving"
          @change="save()"
        />
        <span class="text-[12.5px] font-mono text-[#33424a] w-10 text-right">
          {{ Math.round(cfg.alpha * 100) }}%
        </span>
      </div>
    </label>

    <label
      v-for="it in items"
      :key="it.key"
      class="flex items-center justify-between gap-3"
    >
      <span class="text-[13.5px] font-medium text-[#33424a]">{{ it.label }}</span>
      <label class="switch">
        <input
          v-model="cfg[it.key]"
          type="checkbox"
          :disabled="loading || saving"
          @change="save()"
        />
        <span class="slider" />
      </label>
    </label>

  </section>
</template>
