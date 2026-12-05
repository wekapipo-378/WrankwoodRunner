<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { api, type NavConfig } from '../api/client'
import { pushToast } from '../stores/waaStore'

// 自动重开设置：存在 out/nav_dev.json，下次按「开始运行」才生效
const cfg = ref<NavConfig>({ auto_restart: false, practice: true, leak_limit: 1, max_failures: 0 })
const loading = ref(false)
const saving = ref(false)

async function load(): Promise<void> {
  loading.value = true
  try {
    cfg.value = await api.getNavConfig()
  } catch (err) {
    pushToast('error', `读不到自动重开设置：${err instanceof Error ? err.message : String(err)}`)
  } finally {
    loading.value = false
  }
}

async function save(): Promise<void> {
  saving.value = true
  try {
    cfg.value = await api.putNavConfig({
      ...cfg.value,
      leak_limit: Number(cfg.value.leak_limit),
      max_failures: Number(cfg.value.max_failures ?? 0),
    })
    pushToast('success', '自动重开设置已保存，下次开始运行时生效')
  } catch (err) {
    pushToast('error', `保存失败：${err instanceof Error ? err.message : String(err)}`)
    await load()
  } finally {
    saving.value = false
  }
}

onMounted(load)
</script>

<template>
  <section class="paper-card px-5 py-4 space-y-3">
    <div class="flex items-center justify-between">
      <h3 class="text-[15px] font-semibold text-[#33424a]">自动重开</h3>
      <label class="switch">
        <input
          v-model="cfg.auto_restart"
          type="checkbox"
          :disabled="loading || saving"
          @change="save"
        />
        <span class="slider" />
      </label>
    </div>

    <label class="flex items-center justify-between gap-3">
      <span class="text-[13.5px] font-medium text-[#33424a]">扣多少血就重开</span>
      <input
        v-model.number="cfg.leak_limit"
        type="number"
        min="1"
        step="1"
        class="paper-input font-mono w-24 text-right"
        :disabled="loading || saving"
        @change="save"
      />
    </label>

    <label class="flex items-center justify-between gap-3">
      <span class="text-[13.5px] font-medium text-[#33424a]">连续失败多少把就停</span>
      <input
        v-model.number="cfg.max_failures"
        type="number"
        min="0"
        step="1"
        class="paper-input font-mono w-24 text-right"
        title="填 0 表示一直重开"
        :disabled="loading || saving"
        @change="save"
      />
    </label>
  </section>
</template>
