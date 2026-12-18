<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { RefreshCw } from 'lucide-vue-next'
import {
  assignTileToSelectedAction,
  fetchMap,
  pushToast,
  useWwrStore,
} from '../stores/wwrStore'
import type { DeployedUnit, MapTile } from '../types/wwr'

const { axis, mapData, mapLoading, mapError, runtime, selectedAction } = useWwrStore()

const containerRef = ref<HTMLDivElement | null>(null)
const canvasRef = ref<HTMLCanvasElement | null>(null)
const hoveredTile = ref<MapTile | null>(null)
const lastClickedPos = ref<string | null>(null)

interface GridMetrics {
  originX: number
  originY: number
  tileSize: number
  cols: number
  rows: number
}

let metrics: GridMetrics | null = null
let resizeObserver: ResizeObserver | null = null

const currentAction = computed(() => {
  if (!runtime.current_action_id) return null
  return axis.value.actions.find((a) => a.id === runtime.current_action_id) ?? null
})

interface TileVisual {
  fill: string
  stroke: string
  label: string
  badge?: string
  badgeColor?: string
  hatch?: boolean
}

function classifyTile(tile: MapTile): TileVisual {
  const key = (tile.tile_key || '').toLowerCase()
  const buildable = String(tile.buildable_type ?? 0).toUpperCase()
  const isBuildable = buildable !== '0' && buildable !== 'NONE'

  if (key.includes('flystart') || key === 'tile_start') {
    return {
      fill: '#2A1218',
      stroke: '#E0435F',
      label: key.includes('fly') ? '空军出怪口' : '出怪口',
      badge: '出',
      badgeColor: '#E0435F',
    }
  }
  if (key === 'tile_end') {
    return {
      fill: '#173036',
      stroke: '#5FB3BF',
      label: '保护目标',
      badge: '门',
      badgeColor: '#5FB3BF',
    }
  }
  if (key.includes('hole')) {
    return {
      fill: '#1A1219',
      stroke: '#4A3940',
      label: '特种坑',
      badge: '坑',
      badgeColor: '#8A7A80',
      hatch: true,
    }
  }
  if (key.includes('forbidden') || key === 'tile_empty') {
    return {
      fill: '#120D14',
      stroke: '#2A1F25',
      label: '禁区',
    }
  }
  if (key.includes('telin') || key.includes('telout')) {
    return {
      fill: '#241A2E',
      stroke: '#8E7AB5',
      label: key.includes('telin') ? '传送入口' : '传送出口',
      badge: '传',
      badgeColor: '#B79BD6',
    }
  }
  if (key.includes('healing')) {
    return {
      fill: '#173036',
      stroke: '#5FB3BF',
      label: '医疗符文',
      badge: '+',
      badgeColor: '#5FB3BF',
    }
  }
  if (key.includes('grass')) {
    return {
      fill: '#1C2A1E',
      stroke: '#5E8A62',
      label: '草丛',
      badge: '草',
      badgeColor: '#7DB381',
    }
  }
  if (key.includes('volcano') || key.includes('infection') || key.includes('corrosion')) {
    return {
      fill: '#2A2119',
      stroke: '#E8B54A',
      label: '特殊地形',
      badge: '!',
      badgeColor: '#E8B54A',
    }
  }
  if (key.includes('deepwater') || key.includes('deepsea') || key.includes('ice')) {
    return {
      fill: '#14242B',
      stroke: '#4A7E8C',
      label: '水域/冰面',
    }
  }
  if (tile.height_type === 1 || key.includes('wall')) {
    if (isBuildable) {
      return {
        fill: '#5E4953',
        stroke: '#6A5058',
        label: '高台 (可部署)',
      }
    }
    return {
      fill: '#3A2C33',
      stroke: '#4A3940',
      label: '高台 (不可部署)',
    }
  }
  if (isBuildable || key.includes('road')) {
    return {
      fill: isBuildable ? '#3A2C33' : '#241A20',
      stroke: isBuildable ? '#4A3940' : '#2E2228',
      label: isBuildable ? '地面 (可部署)' : '路径',
    }
  }
  return {
    fill: '#2A1F25',
    stroke: '#3A2A30',
    label: key || '地面',
  }
}

function drawDirectionArrow(
  ctx: CanvasRenderingContext2D,
  cx: number,
  cy: number,
  size: number,
  dir: string | null | undefined,
  color: string,
): void {
  if (!dir) return
  let angle = 0
  switch (dir.toLowerCase()) {
    case 'right':
    case '右':
      angle = 0
      break
    case 'down':
    case '下':
      angle = Math.PI / 2
      break
    case 'left':
    case '左':
      angle = Math.PI
      break
    case 'up':
    case '上':
      angle = -Math.PI / 2
      break
    default:
      return
  }

  ctx.save()
  ctx.translate(cx, cy)
  ctx.rotate(angle)
  const r = size * 0.43
  ctx.beginPath()
  ctx.moveTo(r, 0)
  ctx.lineTo(r - size * 0.16, -size * 0.12)
  ctx.lineTo(r - size * 0.16, size * 0.12)
  ctx.closePath()
  ctx.fillStyle = color
  ctx.fill()
  ctx.restore()
}

function findDeployedOnTile(tile: MapTile): DeployedUnit | undefined {
  const posUpper = tile.pos.toUpperCase()
  return runtime.deployed.find((d) => {
    if (d.pos && d.pos.toUpperCase() === posUpper) return true
    if (d.tile_pos && d.tile_pos[0] === tile.col && d.tile_pos[1] === tile.row) return true
    return false
  })
}

function renderCanvas(): void {
  const canvas = canvasRef.value
  const container = containerRef.value
  if (!canvas || !container) return

  const rect = container.getBoundingClientRect()
  const cssW = Math.max(120, Math.floor(rect.width))
  const cssH = Math.max(160, Math.floor(rect.height))
  const dpr = Math.min(window.devicePixelRatio || 1, 2)

  if (canvas.width !== Math.floor(cssW * dpr) || canvas.height !== Math.floor(cssH * dpr)) {
    canvas.width = Math.floor(cssW * dpr)
    canvas.height = Math.floor(cssH * dpr)
    canvas.style.width = `${cssW}px`
    canvas.style.height = `${cssH}px`
  }

  const ctx = canvas.getContext('2d')
  if (!ctx) return

  ctx.save()
  ctx.scale(dpr, dpr)
  ctx.clearRect(0, 0, cssW, cssH)

  // Soft mist paper canvas background
  ctx.fillStyle = '#120D14'
  ctx.fillRect(0, 0, cssW, cssH)

  const m = mapData.value
  if (!m || !m.tiles || m.tiles.length === 0) {
    metrics = null
    ctx.restore()
    return
  }

  const rows = m.height
  const cols = m.width
  const padLeft = 22
  const padRight = 10
  const padTop = 10
  const padBottom = 22

  const availW = Math.max(40, cssW - padLeft - padRight)
  const availH = Math.max(40, cssH - padTop - padBottom)
  const tileSize = Math.floor(Math.min(availW / cols, availH / rows))
  const gridW = tileSize * cols
  const gridH = tileSize * rows
  const originX = Math.floor(padLeft + (availW - gridW) / 2)
  const originY = Math.floor(padTop + (availH - gridH) / 2)

  metrics = { originX, originY, tileSize, cols, rows }

  const selectedPos = selectedAction.value?.pos?.toUpperCase() ?? null
  const activePos = currentAction.value?.pos?.toUpperCase() ?? null

  for (let r = 0; r < rows; r++) {
    const rowTiles = m.tiles[r]
    if (!rowTiles) continue
    for (let c = 0; c < cols; c++) {
      const tile = rowTiles[c]
      if (!tile) continue
      const x = originX + c * tileSize
      const y = originY + r * tileSize
      const gap = tileSize >= 26 ? 1.5 : 1
      const tx = x + gap
      const ty = y + gap
      const tw = tileSize - gap * 2
      const th = tileSize - gap * 2

      const vis = classifyTile(tile)
      ctx.fillStyle = vis.fill
      ctx.fillRect(tx, ty, tw, th)

      // Subtle highland top highlight
      if (tile.height_type === 1) {
        ctx.fillStyle = 'rgba(237,230,227,0.14)'
        ctx.fillRect(tx, ty, tw, Math.max(2, th * 0.13))
      }

      // Diagonal hatch for holes
      if (vis.hatch) {
        ctx.strokeStyle = 'rgba(138,122,128,0.55)'
        ctx.lineWidth = 1
        ctx.beginPath()
        ctx.moveTo(tx + 3, ty + th - 3)
        ctx.lineTo(tx + tw - 3, ty + 3)
        ctx.stroke()
      }

      // Soft tile border
      ctx.strokeStyle = vis.stroke
      ctx.lineWidth = 1
      ctx.strokeRect(tx + 0.5, ty + 0.5, tw - 1, th - 1)

      // Subtle coordinate label inside tile
      if (tileSize >= 28) {
        ctx.fillStyle = 'rgba(237,230,227,0.38)'
        ctx.font = `600 ${Math.max(8, Math.floor(tileSize * 0.22))}px "IBM Plex Mono", monospace`
        ctx.textAlign = 'left'
        ctx.textBaseline = 'top'
        ctx.fillText(tile.pos, tx + 3, ty + 2)
      }

      // Special tile character
      if (vis.badge && tileSize >= 20) {
        ctx.fillStyle = vis.badgeColor || '#EDE6E3'
        ctx.font = `700 ${Math.max(9, Math.floor(tileSize * 0.3))}px sans-serif`
        ctx.textAlign = 'center'
        ctx.textBaseline = 'middle'
        ctx.fillText(vis.badge, x + tileSize / 2, y + tileSize / 2 + 2)
      }

      // Deployed operator
      const dep = findDeployedOnTile(tile)
      if (dep) {
        const cx = x + tileSize / 2
        const cy = y + tileSize / 2
        const rad = Math.max(6, tileSize * 0.34)
        const isSelectedUnit =
          runtime.selected_unit &&
          (dep.unit === runtime.selected_unit || dep.alias === runtime.selected_unit)

        ctx.beginPath()
        ctx.arc(cx, cy, rad, 0, Math.PI * 2)
        ctx.fillStyle = isSelectedUnit ? '#E8B54A' : '#5FB3BF'
        ctx.fill()
        ctx.lineWidth = 1.6
        ctx.strokeStyle = '#0D0A0E'
        ctx.stroke()

        const shortName = (dep.alias || dep.unit || '?').slice(0, tileSize >= 44 ? 3 : 2)
        ctx.fillStyle = '#0D0A0E'
        ctx.font = `700 ${Math.max(9, Math.floor(tileSize * 0.24))}px sans-serif`
        ctx.textAlign = 'center'
        ctx.textBaseline = 'middle'
        ctx.fillText(shortName, cx, cy)

        drawDirectionArrow(
          ctx,
          cx,
          cy,
          tileSize,
          dep.direction,
          isSelectedUnit ? '#E8B54A' : '#5FB3BF',
        )
      }

      // Selected action row highlight
      const tileUpper = tile.pos.toUpperCase()
      if (selectedPos && tileUpper === selectedPos) {
        ctx.strokeStyle = '#5FB3BF'
        ctx.lineWidth = 2.2
        ctx.strokeRect(tx + 1, ty + 1, tw - 2, th - 2)
        if (selectedAction.value?.kind === 'deploy' && selectedAction.value.dir) {
          drawDirectionArrow(
            ctx,
            x + tileSize / 2,
            y + tileSize / 2,
            tileSize,
            selectedAction.value.dir,
            '#5FB3BF',
          )
        }
      }

      // Currently executing action highlight
      if (activePos && tileUpper === activePos) {
        ctx.strokeStyle = '#E8B54A'
        ctx.lineWidth = 2.5
        ctx.strokeRect(tx - 0.5, ty - 0.5, tw + 1, th + 1)
      }

      // Hover highlight
      if (hoveredTile.value && hoveredTile.value.pos === tile.pos) {
        ctx.fillStyle = 'rgba(95,179,191,0.18)'
        ctx.fillRect(tx, ty, tw, th)
        ctx.strokeStyle = '#5FB3BF'
        ctx.lineWidth = 1.5
        ctx.strokeRect(tx + 0.5, ty + 0.5, tw - 1, th - 1)
      }
    }
  }

  // Row letters (A bottom -> top)
  ctx.fillStyle = '#9C8F93'
  ctx.font = '600 11px "IBM Plex Mono", monospace'
  ctx.textAlign = 'right'
  ctx.textBaseline = 'middle'
  for (let r = 0; r < rows; r++) {
    const letter = String.fromCharCode('A'.charCodeAt(0) + (rows - 1 - r))
    ctx.fillText(letter, originX - 6, originY + r * tileSize + tileSize / 2)
  }

  // Col numbers
  ctx.textAlign = 'center'
  ctx.textBaseline = 'top'
  for (let c = 0; c < cols; c++) {
    ctx.fillText(String(c + 1), originX + c * tileSize + tileSize / 2, originY + gridH + 5)
  }

  ctx.restore()
}

function getTileAtClientPoint(clientX: number, clientY: number): MapTile | null {
  const canvas = canvasRef.value
  const m = mapData.value
  if (!canvas || !m || !metrics) return null
  const rect = canvas.getBoundingClientRect()
  const x = clientX - rect.left
  const y = clientY - rect.top
  const c = Math.floor((x - metrics.originX) / metrics.tileSize)
  const r = Math.floor((y - metrics.originY) / metrics.tileSize)
  if (r < 0 || r >= metrics.rows || c < 0 || c >= metrics.cols) return null
  return m.tiles[r]?.[c] ?? null
}

function onPointerMove(ev: MouseEvent): void {
  const tile = getTileAtClientPoint(ev.clientX, ev.clientY)
  if (tile?.pos !== hoveredTile.value?.pos) {
    hoveredTile.value = tile
    renderCanvas()
  }
}

function onPointerLeave(): void {
  if (hoveredTile.value) {
    hoveredTile.value = null
    renderCanvas()
  }
}

function onCanvasClick(ev: MouseEvent): void {
  const tile = getTileAtClientPoint(ev.clientX, ev.clientY)
  if (!tile) return
  lastClickedPos.value = tile.pos
  const ok = assignTileToSelectedAction(tile.pos)
  if (ok) {
    pushToast('info', `坐标已填入当前选中行：${tile.pos}`, 1800)
  }
  renderCanvas()
}

const hoveredInfo = computed(() => {
  const t = hoveredTile.value
  if (!t) return null
  const vis = classifyTile(t)
  const dep = findDeployedOnTile(t)
  return {
    pos: t.pos,
    terrain: vis.label,
    dep,
  }
})

watch(
  [mapData, () => runtime.deployed, () => runtime.selected_unit, () => runtime.current_action_id, selectedAction],
  () => {
    renderCanvas()
  },
  { deep: true, flush: 'post' },
)

watch(containerRef, (el, old) => {
  if (old && resizeObserver) resizeObserver.unobserve(old)
  if (!el) return
  if (!resizeObserver) resizeObserver = new ResizeObserver(() => renderCanvas())
  resizeObserver.observe(el)
  renderCanvas()
})

onMounted(() => {
  renderCanvas()
  if (containerRef.value) {
    resizeObserver = new ResizeObserver(() => renderCanvas())
    resizeObserver.observe(containerRef.value)
  }
})

onBeforeUnmount(() => {
  resizeObserver?.disconnect()
  resizeObserver = null
})
</script>

<template>
  <section class="velvet-card px-4 pt-3 pb-3.5 flex flex-col gap-2.5">
    <!-- Header -->
    <div class="flex items-center justify-between gap-2 text-[13px]">
      <div class="flex items-baseline gap-2 min-w-0">
        <span class="serif text-[18px] leading-none">地图</span>
        <span v-if="mapData" class="text-[12px] text-[#9C8F93] truncate font-mono">
          {{ mapData.code }} {{ mapData.name }}
        </span>
      </div>

      <div class="flex items-center gap-2 text-[12px] text-[#9C8F93] shrink-0">
        <span v-if="hoveredInfo" class="font-mono text-[#5FB3BF]">
          {{ hoveredInfo.pos }} · {{ hoveredInfo.terrain }}
          <template v-if="hoveredInfo.dep"> · {{ hoveredInfo.dep.unit }}</template>
        </span>
        <span v-else-if="lastClickedPos" class="font-mono text-[#5FB3BF]">
          已填 {{ lastClickedPos }}
        </span>

        <button
          v-if="axis.meta.stage_code"
          type="button"
          class="p-1 rounded text-[#9C8F93] hover:text-[#5FB3BF]"
          title="重新加载地图"
          @click="fetchMap(axis.meta.stage_code)"
        >
          <RefreshCw class="w-3.5 h-3.5" :class="mapLoading ? 'animate-spin text-[#5FB3BF]' : ''" />
        </button>
      </div>
    </div>

    <!-- Canvas Container -->
    <div
      v-if="mapData"
      ref="containerRef"
      class="relative h-[260px] w-full rounded-[10px] overflow-hidden"
    >
      <canvas
        ref="canvasRef"
        class="block w-full h-full cursor-crosshair"
        @mousemove="onPointerMove"
        @mouseleave="onPointerLeave"
        @click="onCanvasClick"
      />

    </div>

    <!-- 没地图：只留一行提示，卡片按内容收矮 -->
    <div
      v-else
      class="min-h-[56px] px-4 py-2.5 border border-dashed border-[#3A2A30] flex items-center justify-center text-center"
    >
      <p v-if="mapLoading" class="m-0 text-[12.5px] text-[#5FB3BF]">正在加载关卡地图...</p>
      <p v-else-if="mapError" class="m-0 text-[12.5px] text-[#E0435F] max-w-xs">{{ mapError }}</p>
      <p v-else class="m-0 text-[12.5px] text-[#9C8F93] max-w-xs leading-relaxed">
        在「轴设置」页填写关卡代号（如 <span class="font-mono text-[#EDE6E3]">1-7</span>）并加载地图
      </p>
    </div>

    <!-- Light Inline Legend (no capsules) -->
    <div v-if="mapData" class="flex flex-wrap items-center gap-2 text-[11.5px] text-[#9C8F93]">
      <div class="flex flex-wrap items-center gap-3">
        <span class="inline-flex items-center gap-1">
          <span class="w-2.5 h-2.5 rounded-[2px] bg-[#5E4953] border border-[#6A5058]" />高台
        </span>
        <span class="inline-flex items-center gap-1">
          <span class="w-2.5 h-2.5 rounded-[2px] bg-[#3A2C33] border border-[#4A3940]" />地面
        </span>
        <span class="inline-flex items-center gap-1">
          <span class="w-2.5 h-2.5 rounded-[2px] bg-[#2A1218] border border-[#E0435F]" />出怪口
        </span>
        <span class="inline-flex items-center gap-1">
          <span class="w-2.5 h-2.5 rounded-[2px] bg-[#173036] border border-[#5FB3BF]" />蓝门
        </span>
        <span class="inline-flex items-center gap-1">
          <span class="w-2.5 h-2.5 rounded-[2px] bg-[#1A1219] border border-[#4A3940]" />坑
        </span>
      </div>
    </div>
  </section>
</template>
