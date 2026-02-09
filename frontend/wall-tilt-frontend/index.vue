<template>
  <div class="page">
    <n-card title="墙体倾斜实时监测（前后端分离版）" size="large">
      <div class="layout">
        <!-- 左侧：X / Y 随时间散点图 -->
        <div class="left">
          <n-card
            title="X 位移随时间（中心为 0，散点）"
            size="small"
            class="panel"
          >
            <canvas ref="xCanvas" width="600" height="260"></canvas>
          </n-card>

          <n-card
            title="Y 位移随时间（中心为 0，散点）"
            size="small"
            class="panel"
          >
            <canvas ref="yCanvas" width="600" height="260"></canvas>
          </n-card>
        </div>

        <!-- 右侧：128×128 网格 + 最近 20 个点 -->
        <div class="right">
          <n-card
            title="128 × 128 平面点图（最近 20 个点）"
            size="small"
            class="panel"
          >
            <div class="grid-wrapper">
              <canvas
                ref="gridCanvas"
                width="512"
                height="512"
                class="grid-layer"
              ></canvas>
              <canvas
                ref="pointsCanvas"
                width="512"
                height="512"
                class="points-layer"
              ></canvas>
            </div>
          </n-card>
        </div>
      </div>

      <div class="note">
        左侧两幅图：显示相对于中心点 (63.5, 63.5) 的 Δx、Δy 随时间变化的散点图，
        <b>按真实时间轴滑动，只展示最近一段时间窗口</b>，新点从右侧进入，旧点从左侧滑出；<br />
        右侧：128×128 网格上最近 20 个点的位置。
      </div>
    </n-card>
  </div>
</template>

<script setup lang="ts">
import { onMounted, onBeforeUnmount, ref } from 'vue'

/** 后端基础地址：优先用环境变量 VITE_BACKEND_BASE，其次用默认 IP */
// @ts-ignore  忽略这一行的 TypeScript 插件报错（Vite 实际是支持 import.meta 的）
const BACKEND_BASE = 'http://172.16.20.127:10014'

/** 中心坐标，对应原始 0~127 的 63.5（用来计算 Δx/Δy） */
const CENTER = 63.5

/** 左侧时间图显示最近多少毫秒的历史（马里奥窗口长度） */
const TIME_WINDOW_MS = 5000 // 5 秒

const xCanvas = ref<HTMLCanvasElement | null>(null)
const yCanvas = ref<HTMLCanvasElement | null>(null)
const gridCanvas = ref<HTMLCanvasElement | null>(null)
const pointsCanvas = ref<HTMLCanvasElement | null>(null)

/** 定时器 id，用于轮询 /coords_data */
let timer: number | null = null

interface Point {
  x: number
  y: number
  color?: string
  size?: number
}

interface HistoryPoint {
  t_ms: number
  x: number
  y: number
}

interface CoordsResp {
  points: Point[]
  interval_ms: number
  history: HistoryPoint[]
}

/** 画右侧 128×128 网格（只画一次，后面只刷新点层） */
function drawGrid() {
  const canvas = gridCanvas.value
  if (!canvas) return
  const ctx = canvas.getContext('2d')
  if (!ctx) return

  const W = canvas.width
  const H = canvas.height
  const GRID_SIZE = 128
  const scale = (W - 1) / (GRID_SIZE - 1)

  ctx.clearRect(0, 0, W, H)
  ctx.fillStyle = '#050608'
  ctx.fillRect(0, 0, W, H)

  // 网格线
  ctx.strokeStyle = '#333333'
  ctx.lineWidth = 1
  for (let i = 0; i < GRID_SIZE; i += 16) {
    const x = i * scale
    ctx.beginPath()
    ctx.moveTo(x, 0)
    ctx.lineTo(x, H)
    ctx.stroke()

    const y = i * scale
    ctx.beginPath()
    ctx.moveTo(0, H - 1 - y)
    ctx.lineTo(W, H - 1 - y)
    ctx.stroke()
  }

  // 边框
  ctx.strokeStyle = '#888888'
  ctx.lineWidth = 1.2
  ctx.strokeRect(0.5, 0.5, W - 1, H - 1)

  // 坐标标签（概念上是 -63.5~63.5，对应逻辑坐标）
  ctx.fillStyle = '#aaaaaa'
  ctx.font =
    '12px -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif'
  ctx.fillText('(-63.5, -63.5)', 6, H - 10)
  ctx.fillText('(63.5, 63.5)', W - 90, 18)
}

/** 画坐标轴 + 0 线（以中心为 0 的对称坐标） */
function drawAxes(
  ctx: CanvasRenderingContext2D,
  W: number,
  H: number,
  leftPad: number,
  rightPad: number,
  topPad: number,
  bottomPad: number,
  vMin: number,
  vMax: number,
  coordKey: 'x' | 'y',
) {
  const plotH = H - topPad - bottomPad

  ctx.strokeStyle = '#555555'
  ctx.lineWidth = 1

  // y 轴
  ctx.beginPath()
  ctx.moveTo(leftPad, topPad)
  ctx.lineTo(leftPad, H - bottomPad)
  ctx.stroke()

  // 0 线（虚线）
  const zeroNorm = (0 - vMin) / (vMax - vMin)
  const zeroY = H - bottomPad - zeroNorm * plotH
  ctx.setLineDash([6, 4])
  ctx.beginPath()
  ctx.moveTo(leftPad, zeroY)
  ctx.lineTo(W - rightPad, zeroY)
  ctx.stroke()
  ctx.setLineDash([])

  // 文本
  ctx.fillStyle = '#888888'
  ctx.font =
    '11px -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif'

  ctx.fillText(vMax.toFixed(1), 4, topPad + 8)
  ctx.fillText('0', 10, zeroY + 4)
  ctx.fillText(vMin.toFixed(1), 4, H - bottomPad)

  ctx.fillText('时间', (W + leftPad - rightPad) / 2 - 15, H - 6)
  ctx.fillText(
    coordKey.toUpperCase(),
    W - rightPad - 24,
    topPad + 10,
  )
}

/**
 * 左侧时间散点图（马里奥版）：
 * - 横轴使用真实时间 t_ms
 * - 只显示最近 TIME_WINDOW_MS 时间窗口
 * - 窗口向右滑动：新点从右侧进入，旧点从左侧滑出
 */
function drawTimeChart(
  canvas: HTMLCanvasElement | null,
  history: HistoryPoint[],
  coordKey: 'x' | 'y',
) {
  if (!canvas) return
  const ctx = canvas.getContext('2d')
  if (!ctx) return

  const W = canvas.width
  const H = canvas.height

  ctx.clearRect(0, 0, W, H)

  const leftPad = 40
  const rightPad = 16
  const topPad = 10
  const bottomPad = 28

  // —— 1. 没有数据：只画空坐标轴 —— //
  if (!history || history.length === 0) {
    drawAxes(
      ctx,
      W,
      H,
      leftPad,
      rightPad,
      topPad,
      bottomPad,
      -1,
      1,
      coordKey,
    )
    return
  }

  // 确保按时间排序（后端一般已经排好，这里做一次兜底）
  const sorted = [...history].sort((a, b) => a.t_ms - b.t_ms)

  // —— 2. 以最新点为右边界，确定时间窗口 —— //
  const latest = sorted[sorted.length - 1]
  const latestTime = latest.t_ms
  const windowStart = latestTime - TIME_WINDOW_MS

  // 只保留窗口内的点（t_ms >= windowStart）
  let visible = sorted.filter((p) => p.t_ms >= windowStart)
  if (visible.length === 0) {
    // 全在窗口左侧，至少保留一个最新点，避免闪烁
    visible = [latest]
  }

  // —— 3. 自动纵轴范围：根据 Δx / Δy 取对称区间 —— //
  let vMin = -1
  let vMax = 1
  const values = visible.map((p) =>
    coordKey === 'x' ? p.x - CENTER : p.y - CENTER,
  )
  const minVal = Math.min(...values)
  const maxVal = Math.max(...values)
  let maxAbs = Math.max(Math.abs(minVal), Math.abs(maxVal))
  if (maxAbs < 1) maxAbs = 1
  vMin = -maxAbs
  vMax = maxAbs

  // —— 4. 画坐标轴 + 0 线 —— //
  drawAxes(
    ctx,
    W,
    H,
    leftPad,
    rightPad,
    topPad,
    bottomPad,
    vMin,
    vMax,
    coordKey,
  )

  const plotW = W - leftPad - rightPad
  const plotH = H - topPad - bottomPad

  // —— 5. 把真实时间映射到横轴 —— //
  const denom = TIME_WINDOW_MS || 1

  ctx.globalAlpha = 0.85
  ctx.fillStyle = coordKey === 'x' ? '#4f9cff' : '#ff6b81'
  const radius = 2.5

  visible.forEach((p) => {
    // 这个点在时间窗口中的相对位置（0 左，1 右）
    let tRel = (p.t_ms - windowStart) / denom
    if (tRel < 0) tRel = 0
    if (tRel > 1) tRel = 1

    const xPix = leftPad + tRel * plotW

    const value =
      coordKey === 'x' ? p.x - CENTER : p.y - CENTER
    const yNorm = (value - vMin) / (vMax - vMin)
    const yPix = H - bottomPad - yNorm * plotH

    ctx.beginPath()
    ctx.arc(xPix, yPix, radius, 0, Math.PI * 2)
    ctx.fill()
  })

  // —— 6. 最新点高亮 + 显示 Δx / Δy 数值 —— //
  const last = latest
  const lastValue =
    coordKey === 'x' ? last.x - CENTER : last.y - CENTER

  let lastRel = (last.t_ms - windowStart) / denom
  if (lastRel < 0) lastRel = 0
  if (lastRel > 1) lastRel = 1
  const xLast = leftPad + lastRel * plotW
  const yNormLast = (lastValue - vMin) / (vMax - vMin)
  const yLast = H - bottomPad - yNormLast * plotH

  ctx.beginPath()
  ctx.arc(xLast, yLast, 4, 0, Math.PI * 2)
  ctx.fillStyle = coordKey === 'x' ? '#4f9cff' : '#ff6b81'
  ctx.globalAlpha = 1
  ctx.fill()

  ctx.fillStyle = '#cccccc'
  ctx.font =
    '11px -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif'
  const label = coordKey === 'x' ? 'Δx' : 'Δy'
  const txt = `${label} = ${lastValue.toFixed(2)}`
  ctx.fillText(txt, leftPad + 5, topPad + 12)
}

/** 主轮询：从后端取一次数据，更新三张图，然后根据 interval_ms 再约下一次 */
async function fetchAndDrawOnce() {
  try {
    const resp = await fetch(
      `${BACKEND_BASE}/coords_data?_=${Date.now()}`,
      { cache: 'no-store' },
    )
    if (!resp.ok) {
      // 后端暂时没起来，稍后重试
      timer = window.setTimeout(fetchAndDrawOnce, 1000)
      return
    }

    const data = (await resp.json()) as CoordsResp

    // 左边两个时间散点图（马里奥时间轴）
    drawTimeChart(xCanvas.value, data.history || [], 'x')
    drawTimeChart(yCanvas.value, data.history || [], 'y')

    // 右边点图（只刷新点层）
    const pc = pointsCanvas.value
    if (pc) {
      const ctx = pc.getContext('2d')
      if (ctx) {
        const size = pc.width
        const GRID_SIZE = 128
        const scale = (size - 1) / (GRID_SIZE - 1)

        ctx.clearRect(0, 0, pc.width, pc.height)
        ctx.globalAlpha = 0.95

        ;(data.points || []).forEach((p) => {
          const xPix = p.x * scale
          const yPix = size - 1 - p.y * scale
          const color = p.color || '#ff4d4f'
          const r = p.size ?? 4

          ctx.beginPath()
          ctx.arc(xPix, yPix, r, 0, Math.PI * 2)
          ctx.fillStyle = color
          ctx.fill()
        })
      }
    }

    const interval =
      data.interval_ms && data.interval_ms > 50
        ? data.interval_ms
        : 200
    timer = window.setTimeout(fetchAndDrawOnce, interval)
  } catch (e) {
    console.error('fetch /coords_data error', e)
    timer = window.setTimeout(fetchAndDrawOnce, 1000)
  }
}

onMounted(() => {
  drawGrid()
  fetchAndDrawOnce()
})

onBeforeUnmount(() => {
  if (timer !== null) {
    window.clearTimeout(timer)
    timer = null
  }
})
</script>

<style scoped>
.page {
  padding: 16px;
}

.layout {
  display: flex;
  gap: 16px;
  align-items: stretch;
}

.left {
  flex: 3;
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.right {
  flex: 2;
  min-width: 540px;
}

.panel {
  height: 100%;
}

.grid-wrapper {
  position: relative;
  width: 512px;
  height: 512px;
  margin: 0 auto;
}

.grid-layer,
.points-layer {
  position: absolute;
  left: 0;
  top: 0;
}

.note {
  margin-top: 8px;
  font-size: 12px;
  color: #999999;
  text-align: center;
}
</style>
