<script setup lang="ts">
import { onMounted, ref, watch } from 'vue'
import { api } from '../api/client'
import {
  applyLoadedAxis,
  pushToast,
  saveCurrentAxis,
  useWwrStore,
} from '../stores/wwrStore'
import {
  formatBytes,
  formatFileTime,
  stripAxisExtension,
} from '../utils/format'
import type { AxisFileItem } from '../types/wwr'

const emit = defineEmits<{
  loaded: []
}>()

const { runtime, axis } = useWwrStore()

const files = ref<AxisFileItem[]>([])
const loading = ref(false)
const working = ref(false)
const openingPath = ref<string | null>(null)

const newName = ref('新战术轴')
const newStage = ref('')
const saveFilename = ref(stripAxisExtension(runtime.axis_path) || '')

watch(
  () => runtime.axis_path,
  (val) => {
    const clean = stripAxisExtension(val)
    if (clean) {
      saveFilename.value = clean
    }
  },
)

function fileExt(item: AxisFileItem): string {
  const e = item.ext || item.type || ''
  if (e) return e.replace(/^\./, '').toLowerCase()
  const lower = (item.name || item.path || '').toLowerCase()
  if (lower.endsWith('.json')) return 'json'
  return ''
}

function fileFormatLabel(item: AxisFileItem): string {
  const ext = fileExt(item)
  if (ext === 'json') return 'JSON'
  return ext.toUpperCase() || '文件'
}

function isCurrentFile(item: AxisFileItem): boolean {
  if (!runtime.axis_path) return false
  return runtime.axis_path.toLowerCase() === item.path.toLowerCase()
}

async function refreshFiles(): Promise<void> {
  loading.value = true
  try {
    const res = await api.listAxes()
    files.value = res.files || []
  } catch (err) {
    pushToast('error', `获取轴列表失败: ${err instanceof Error ? err.message : ''}`)
  } finally {
    loading.value = false
  }
}

async function onOpenFile(item: AxisFileItem): Promise<void> {
  if (working.value) return
  working.value = true
  openingPath.value = item.path
  try {
    const res = await api.loadAxis(item.path)
    applyLoadedAxis(res.axis, res.map, item.path, res.warnings)
    pushToast('success', `已打开轴：${stripAxisExtension(item.name)}`)
    emit('loaded')
  } catch (err) {
    pushToast('error', `加载失败: ${err instanceof Error ? err.message : ''}`)
  } finally {
    working.value = false
    openingPath.value = null
  }
}

async function onCreateNew(): Promise<void> {
  working.value = true
  try {
    const res = await api.newAxis(newName.value.trim() || '未命名轴', newStage.value.trim())
    applyLoadedAxis(res.axis, res.map, null)
    saveFilename.value = res.axis.meta.name || ''
    pushToast('success', `已新建轴「${res.axis.meta.name}」`)
    emit('loaded')
  } catch (err) {
    pushToast('error', `新建轴失败: ${err instanceof Error ? err.message : ''}`)
  } finally {
    working.value = false
  }
}

async function onSaveAs(): Promise<void> {
  const raw = saveFilename.value.trim()
  // Pass only pure filename stem (backend joins into axes/<name>.json automatically)
  const cleanName = raw ? stripAxisExtension(raw) : ''
  const p = await saveCurrentAxis(cleanName || undefined)
  if (p) {
    saveFilename.value = stripAxisExtension(p)
    await refreshFiles()
  }
}

onMounted(() => {
  void refreshFiles()
})
</script>

<template>
  <div class="flex flex-wrap gap-5 items-start">
    <!-- 本地轴列表 -->
    <section aria-label="本地轴文件" class="velvet-card flex-[999_1_560px] min-w-0 flex flex-col">
      <div class="flex flex-wrap justify-between items-baseline gap-2 px-4 pt-3.5 pb-2.5">
        <h2 class="m-0 flex items-baseline gap-2.5">
          <span class="serif text-[20px] leading-none">本地轴文件</span>
          <span class="display italic font-bold text-[16px] text-[#9C8F93]">axes/</span>
        </h2>
        <button
          type="button"
          class="btn-soft text-[13px] px-3 min-h-[32px]"
          :disabled="loading"
          @click="refreshFiles"
        >
          {{ loading ? '扫描中...' : '刷新列表' }}
        </button>
      </div>

      <div
        v-if="files.length === 0"
        class="py-8 px-4 text-center text-[12.5px] text-[#9C8F93] border-t border-[#3A2A30]"
      >
        {{ loading ? '正在扫描 axes/ 目录...' : '暂无本地轴文件，可在右侧新建或导入' }}
      </div>

      <div v-else class="overflow-x-auto border-t border-[#3A2A30]">
        <table class="t">
          <thead>
            <tr>
              <th scope="col" class="!w-[46%]">轴</th>
              <th scope="col">格式</th>
              <th scope="col">大小</th>
              <th scope="col">修改时间</th>
              <th scope="col" />
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="item in files"
              :key="item.path"
              class="cursor-pointer transition-colors"
              :class="isCurrentFile(item) ? 'bg-[#1E1520]' : 'hover:bg-[#1A1219]'"
              :style="isCurrentFile(item) ? { boxShadow: 'inset 3px 0 0 #E0435F' } : undefined"
              @click="onOpenFile(item)"
            >
              <th scope="row" class="!font-medium">
                <span class="flex items-center gap-2.5 min-w-0">
                  <span class="truncate">{{ stripAxisExtension(item.name) }}</span>
                  <span
                    v-if="isCurrentFile(item)"
                    class="tw text-[11px] px-1.5 py-px border border-[#E0435F] text-[#E0435F] shrink-0"
                  >编辑中</span>
                </span>
              </th>
              <td class="num text-[#9C8F93]">{{ fileFormatLabel(item) }}</td>
              <td class="num text-[#9C8F93]">{{ formatBytes(item.size) }}</td>
              <td class="num text-[#9C8F93]">{{ formatFileTime(item.mtime) }}</td>
              <td class="text-[12.5px] text-[#5FB3BF] whitespace-nowrap">
                {{ openingPath === item.path ? '打开中...' : '打开' }}
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <!-- 保存当前轴 -->
      <div class="border-t border-dashed border-[#33252B] px-4 py-3.5 flex flex-wrap items-center gap-2">
        <div class="flex flex-1 min-w-[220px] items-center bg-[#0D0A0E] border border-[#4C3A41] focus-within:border-[#E0435F] px-2.5">
          <input
            v-model="saveFilename"
            type="text"
            class="flex-1 min-w-0 bg-transparent border-0 outline-none py-2 text-[13px] text-[#EDE6E3] placeholder:text-[#6f5e63]"
            :placeholder="axis.meta.name || '如：1-7_稳定刷土'"
            @keyup.enter="onSaveAs"
          />
          <span class="num text-[12px] text-[#8A7A80] select-none shrink-0">.json</span>
        </div>
        <button type="button" class="btn-soft text-[13px] shrink-0" :disabled="working" @click="onSaveAs">
          保存 JSON
        </button>
      </div>
    </section>

    <!-- 新建空白轴 -->
    <section aria-label="新建空白轴" class="velvet-card-2 flex-[1_1_300px] min-w-0 flex flex-col">
      <div class="slate" />
      <div class="p-[18px] flex flex-col gap-3.5">
        <h2 class="m-0 serif text-[20px] leading-none">新建空白轴</h2>
        <label class="flex flex-col gap-1.5 text-[13px] text-[#9C8F93]">
          轴名称
          <input
            v-model="newName"
            type="text"
            class="min-h-[42px] px-3 bg-[#0D0A0E] border border-[#4C3A41] text-[#EDE6E3] text-[15px] outline-none focus:border-[#E0435F]"
            placeholder="轴名称"
            @keyup.enter="onCreateNew"
          />
        </label>
        <label class="flex flex-col gap-1.5 text-[13px] text-[#9C8F93]">
          关卡代号
          <input
            v-model="newStage"
            type="text"
            class="num min-h-[42px] px-3 bg-[#0D0A0E] border border-[#4C3A41] text-[#EDE6E3] text-[15px] outline-none focus:border-[#E0435F]"
            placeholder="如 1-7"
            @keyup.enter="onCreateNew"
          />
        </label>
        <button
          type="button"
          class="min-h-[48px] bg-[#E0435F] text-[#0D0A0E] border-0 font-bold text-[15px] tracking-[0.1em] cursor-pointer hover:bg-[#ec5a73] transition-colors disabled:opacity-45"
          :disabled="working"
          @click="onCreateNew"
        >
          新建
        </button>
      </div>
    </section>
  </div>
</template>
