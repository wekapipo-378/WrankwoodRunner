<script setup lang="ts">
import { ref, watch } from 'vue'
import { fetchMap, scheduleAxisSync, useWwrStore } from '../stores/wwrStore'
import { CLOCK_MODE_OPTIONS } from '../utils/format'

const { axis, mapData, mapLoading } = useWwrStore()

const costRatesText = ref(axis.value.settings.cost_rates.join(', '))

watch(
  () => axis.value.settings.cost_rates,
  (rates) => {
    const joined = rates.join(', ')
    if (joined !== costRatesText.value) {
      costRatesText.value = joined
    }
  },
  { deep: true },
)

function commitCostRates(): void {
  const nums = costRatesText.value
    .split(/[,，\s]+/)
    .map((s) => Number(s.trim()))
    .filter((n) => Number.isFinite(n) && n > 0)
  if (nums.length > 0) {
    axis.value.settings.cost_rates = nums
    costRatesText.value = nums.join(', ')
    scheduleAxisSync()
  }
}

function onSettingChange(): void {
  scheduleAxisSync()
}

function onStageCodeAutoLoad(): void {
  const code = axis.value.meta.stage_code.trim().toUpperCase()
  if (code !== axis.value.meta.stage_code) {
    axis.value.meta.stage_code = code
  }
  scheduleAxisSync(true)
  if (!code) {
    void fetchMap('', true)
    return
  }
  if (mapData.value?.code?.toUpperCase() !== code) {
    void fetchMap(code, true)
  }
}

function onLoadStageMap(): void {
  const code = axis.value.meta.stage_code.trim().toUpperCase()
  axis.value.meta.stage_code = code
  scheduleAxisSync(true)
  void fetchMap(code, false)
}

const TOGGLES: Array<{
  key: 'default_2x' | 'end_pause' | 'pause_on_mark' | 'blind_step' | 'deploy_area_first'
  label: string
}> = [
  { key: 'default_2x', label: '默认 2X 倍速' },
  { key: 'end_pause', label: '结束后暂停' },
  { key: 'pause_on_mark', label: '打轴时暂停' },
  { key: 'blind_step', label: '盲步进模式' },
  { key: 'deploy_area_first', label: '默认选中部署区' },
]
</script>

<template>
  <section class="velvet-card flex flex-col">
    <div class="px-[18px] pt-4 pb-2.5 flex flex-col gap-0.5">
      <h1 class="serif text-[30px] leading-tight m-0">当前轴设置</h1>
    </div>

    <div class="px-[18px] pt-1 pb-3.5 grid grid-cols-1 md:grid-cols-2 gap-x-3.5 gap-y-3">
      <label class="flex flex-col gap-1.5 text-[13px] text-[#9C8F93]">
        轴名称
        <input
          v-model="axis.meta.name"
          type="text"
          class="paper-input"
          placeholder="例如: 1-7_稳定刷土"
          @input="onSettingChange"
        />
      </label>

      <label class="flex flex-col gap-1.5 text-[13px] text-[#9C8F93]">
        关卡代号
        <div class="flex gap-1.5">
          <input
            v-model="axis.meta.stage_code"
            type="text"
            class="paper-input num flex-1 min-w-0 uppercase"
            placeholder="如 1-7 / H12-4"
            @blur="onStageCodeAutoLoad"
            @keyup.enter="onStageCodeAutoLoad"
          />
          <button
            type="button"
            class="btn-soft shrink-0 text-[13px] px-3"
            :disabled="mapLoading"
            @click="onLoadStageMap"
          >
            {{ mapLoading ? '加载中' : '加载地图' }}
          </button>
        </div>
      </label>

      <div class="flex flex-col gap-1.5 text-[13px] text-[#9C8F93]">
        回费档位 %
        <input
          v-model="costRatesText"
          type="text"
          class="paper-input num"
          placeholder="100, 50"
          @blur="commitCostRates"
          @keyup.enter="commitCostRates"
        />
      </div>

      <label class="flex flex-col gap-1.5 text-[13px] text-[#9C8F93]">
        默认时钟模式
        <select v-model="axis.settings.clock_mode" class="paper-select" @change="onSettingChange">
          <option v-for="opt in CLOCK_MODE_OPTIONS" :key="opt.value" :value="opt.value">
            {{ opt.label }}
          </option>
        </select>
      </label>
    </div>

    <!-- 开关列表 -->
    <div class="border-t border-dashed border-[#33252B]">
      <div class="flex items-center justify-between gap-5 px-[18px] py-2.5">
        <span class="text-[15px]">开局抢暂停</span>
        <label class="switch">
          <input
            v-model="axis.settings.entry_pause.enabled"
            type="checkbox"
            @change="onSettingChange"
          />
          <span class="slider" />
        </label>
      </div>

      <div
        v-for="t in TOGGLES"
        :key="t.key"
        class="flex items-center justify-between gap-5 px-[18px] py-2.5 border-t border-dashed border-[#33252B]"
      >
        <span class="text-[15px]">{{ t.label }}</span>
        <label class="switch">
          <input v-model="axis.settings[t.key]" type="checkbox" @change="onSettingChange" />
          <span class="slider" />
        </label>
      </div>
    </div>
  </section>
</template>
