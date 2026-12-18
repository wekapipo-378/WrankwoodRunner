<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { api, type ForegroundPolicy } from '../api/client'
import { pushToast } from '../stores/wwrStore'

// 战斗里要点屏幕、按键时游戏不在最前面怎么办：存在 out/foreground.json，下次按「开始运行」生效
const cfg = ref<ForegroundPolicy>({ policy: 'pause' })
const loading = ref(false)
const saving = ref(false)

const options: { value: ForegroundPolicy['policy']; label: string }[] = [
  { value: 'pause', label: '暂停等我' },
  { value: 'focus', label: '提到前台' },
]

async function load(): Promise<void> {
  loading.value = true
  try {
    cfg.value = await api.getForegroundPolicy()
  } catch (err) {
    pushToast('error', `读不到前台设置：${err instanceof Error ? err.message : String(err)}`)
  } finally {
    loading.value = false
  }
}

async function save(): Promise<void> {
  saving.value = true
  try {
    cfg.value = await api.putForegroundPolicy(cfg.value)
    pushToast('success', '已保存，下次开始运行时生效')
  } catch (err) {
    pushToast('error', `保存失败：${err instanceof Error ? err.message : String(err)}`)
    await load()
  } finally {
    saving.value = false
  }
}

function choose(policy: ForegroundPolicy['policy']): void {
  if (cfg.value.policy === policy) return
  cfg.value.policy = policy
  void save()
}

onMounted(load)
</script>

<template>
  <div class="px-[18px] py-3.5 border-b border-dashed border-[#33252B] md:border-b-0 md:border-r flex flex-col gap-3">
    <span class="text-[15px]">游戏不在前台时</span>
    <div
      class="flex flex-col flex-1 border border-[#3A2A30]"
      role="radiogroup"
      aria-label="游戏不在前台时"
    >
      <button
        v-for="opt in options"
        :key="opt.value"
        type="button"
        role="radio"
        :aria-checked="cfg.policy === opt.value"
        class="flex-1 min-h-[52px] flex items-center justify-between gap-3 px-3.5 text-left text-[14px] border-0 border-b border-[#33252B] last:border-b-0 cursor-pointer transition-colors disabled:opacity-45 disabled:cursor-not-allowed"
        :class="
          cfg.policy === opt.value
            ? 'bg-[#2A1218] text-[#EDE6E3]'
            : 'bg-transparent text-[#9C8F93] hover:bg-[#1E1520] hover:text-[#EDE6E3]'
        "
        :disabled="loading || saving"
        @click="choose(opt.value)"
      >
        <span>{{ opt.label }}</span>
        <span
          class="w-3.5 h-3.5 shrink-0 border"
          :class="
            cfg.policy === opt.value
              ? 'border-[#E0435F] bg-[#E0435F] shadow-[inset_0_0_0_3px_#2A1218]'
              : 'border-[#6A5058] bg-transparent'
          "
        />
      </button>
    </div>
  </div>
</template>
