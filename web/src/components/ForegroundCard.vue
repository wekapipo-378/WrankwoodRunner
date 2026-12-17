<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { api, type ForegroundPolicy } from '../api/client'
import { pushToast } from '../stores/wwrStore'

// 战斗里要点屏幕、按键时游戏不在最前面怎么办：存在 out/foreground.json，下次按「开始运行」生效
const cfg = ref<ForegroundPolicy>({ policy: 'pause' })
const loading = ref(false)
const saving = ref(false)

const options: { value: ForegroundPolicy['policy']; label: string; hint: string }[] = [
  {
    value: 'pause',
    label: '暂停',
    hint: 'WWR 不点不按，停下等你：把游戏切回来后按 F5 或网页「继续」',
  },
  {
    value: 'focus',
    label: '提到前台',
    hint: '先把游戏切回最前面再点；切不回来就照「暂停」处理',
  },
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

onMounted(load)
</script>

<template>
  <section class="paper-card px-5 py-4 space-y-3">
    <div>
      <h3 class="text-[15px] font-semibold text-[#33424a]">游戏不在前台时</h3>
      <p class="text-[12.5px] text-[#6b7a82] mt-1">
        战斗里每次点屏幕、按键前都会看一眼游戏在不在最前面。两种都不会晚帧执行：赶不上的动作照样判失败。
      </p>
    </div>

    <label
      v-for="opt in options"
      :key="opt.value"
      class="flex items-start gap-2.5 cursor-pointer"
    >
      <input
        v-model="cfg.policy"
        type="radio"
        name="foreground-policy"
        :value="opt.value"
        class="mt-1"
        :disabled="loading || saving"
        @change="save"
      />
      <span>
        <span class="text-[13.5px] font-medium text-[#33424a]">{{ opt.label }}</span>
        <span class="block text-[12.5px] text-[#6b7a82]">{{ opt.hint }}</span>
      </span>
    </label>
  </section>
</template>
