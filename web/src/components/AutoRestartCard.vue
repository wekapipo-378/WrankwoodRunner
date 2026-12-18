<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { api, type NavConfig } from '../api/client'
import { pushToast, useWwrStore } from '../stores/wwrStore'

const { runtime } = useWwrStore()

// 当前是第几把（自动重开计数），没在跑时按第 1 把显示
const roundNo = computed(() => runtime.round ?? 1)
const roundText = computed(() => String(roundNo.value).padStart(2, '0'))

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
  <section aria-label="自动重开" class="velvet-card flex flex-col">
    <div class="px-[18px] pt-4 pb-[18px] flex flex-col gap-3">
      <div class="flex flex-wrap justify-between items-end gap-3">
        <div class="flex flex-col gap-0.5">
          <h1 class="serif text-[30px] leading-tight m-0">自动重开</h1>
        </div>
        <div class="flex items-center gap-[18px]">
          <span class="tw text-[13px] text-[#9C8F93]">
            TAKE <span class="num text-[#EDE6E3] text-[18px]">{{ roundText }}</span>
          </span>
          <span class="flex items-center gap-2.5 text-[15px]">
            <span :class="cfg.auto_restart ? 'text-[#EDE6E3]' : 'text-[#9C8F93]'">
              {{ cfg.auto_restart ? '已开启' : '已关闭' }}
            </span>
            <label class="switch">
              <input
                v-model="cfg.auto_restart"
                type="checkbox"
                :disabled="loading || saving"
                aria-label="自动重开"
                @change="save"
              />
              <span class="slider" />
            </label>
          </span>
        </div>
      </div>

      <div
        class="grid grid-cols-1 sm:grid-cols-2 gap-x-3.5 gap-y-3 transition-opacity"
        :class="cfg.auto_restart ? 'opacity-100' : 'opacity-45'"
      >
        <label class="flex flex-col gap-1.5 text-[13px] text-[#9C8F93]">
          扣多少血就重开
          <input
            v-model.number="cfg.leak_limit"
            type="number"
            min="1"
            step="1"
            class="num min-h-[40px] px-2.5 bg-[#0D0A0E] border border-[#4C3A41] text-[#EDE6E3] text-[14px] outline-none focus:border-[#E0435F] disabled:cursor-not-allowed"
            :disabled="loading || saving || !cfg.auto_restart"
            @change="save"
          />
        </label>

        <label class="flex flex-col gap-1.5 text-[13px] text-[#9C8F93]">
          连续失败多少把就停（0 = 一直重开）
          <input
            v-model.number="cfg.max_failures"
            type="number"
            min="0"
            step="1"
            class="num min-h-[40px] px-2.5 bg-[#0D0A0E] border border-[#4C3A41] text-[#EDE6E3] text-[14px] outline-none focus:border-[#E0435F] disabled:cursor-not-allowed"
            :disabled="loading || saving || !cfg.auto_restart"
            @change="save"
          />
        </label>
      </div>
    </div>
  </section>
</template>
