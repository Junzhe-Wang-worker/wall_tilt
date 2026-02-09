<template>
  <div class="page">
    <n-card title="墙体倾斜实时监测" size="large">
      <!-- ✅ 右上角按钮：数据查看 + 清空点图 -->
      <template #header-extra>
        <n-space>
          <n-button size="small" @click="openViewer">数据查看</n-button>

          <n-button
            size="small"
            :style="{ backgroundColor: '#fff', color: '#333', border: '1px solid #d9d9d9' }"
            @click="clearCharts"
          >
            清空点图
          </n-button>
        </n-space>
      </template>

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

      <div class="note"></div>
    </n-card>

    <!-- 数据查看弹窗 -->
    <n-modal
      v-model:show="viewerShow"
      preset="card"
      :style="{ width: '1180px', maxWidth: '92vw' }"
      :mask-closable="true"
    >
      <template #header>墙体倾斜监测数据</template>

      <div class="viewer-top">
        <n-date-picker
          v-model:value="rangeValue"
          type="datetimerange"
          clearable
          :placeholder="['开始时间', '结束时间']"
        />
        <n-input
          v-model:value="deviceCode"
          placeholder="设备代码（可选）"
          clearable
          style="width: 240px"
        />
        <n-button type="primary" @click="doQuery" :loading="loadingList">查询</n-button>

        <n-button @click="() => loadLatest(10)" :loading="loadingList">查看最新</n-button>

        <div style="flex: 1"></div>

        <n-space align="center">
          <span class="rt-label">实时刷新</span>
          <n-switch v-model:value="realtime" />
        </n-space>
      </div>

      <n-alert
        v-if="errorMsg"
        type="warning"
        :show-icon="false"
        style="margin: 10px 0"
      >
        {{ errorMsg }}
      </n-alert>

      <div class="viewer-body">
        <!-- 左侧列表 -->
        <n-card title="显示数据" size="small" class="viewer-left">
          <n-spin :show="loadingList" size="large">
            <n-data-table
              :columns="columns"
              :data="listItems"
              :bordered="false"
              :single-line="false"
              :row-key="rowKey"
              :loading="false"
              :pagination="pagination"
              :row-props="rowProps"
              :max-height="520"
            />
            <div v-if="!loadingList && listItems.length === 0" class="empty-tip">
              暂无数据
            </div>
          </n-spin>
        </n-card>

        <!-- 右侧详情 -->
        <n-card title="详情" size="small" class="viewer-right">
          <div v-if="!selectedDetail" class="detail-tip">
            选择左侧一条数据查看详情
          </div>

          <div v-else class="detail-box">
            <div class="detail-meta">
              <div><b>ID：</b>{{ selectedDetail.id }}</div>
              <div><b>设备：</b>{{ selectedDetail.device_code }}</div>
              <div><b>at：</b>{{ selectedDetail.at_time }}</div>
              <div><b>点数：</b>{{ selectedDetail.n_points }}</div>
              <div><b>interval_ms：</b>{{ selectedDetail.interval_ms }}</div>
              <div><b>total_ms：</b>{{ selectedDetail.total_ms }}</div>
              <div><b>created_at：</b>{{ selectedDetail.created_at_time }}</div>
              <div><b>tz：</b>{{ selectedTz }}</div>
            </div>

            <n-divider style="margin: 10px 0" />

            <n-scrollbar style="max-height: 420px">
              <pre class="detail-pre">{{ detailJson }}</pre>
            </n-scrollbar>
          </div>
        </n-card>
      </div>
    </n-modal>
  </div>
</template>

<script setup lang="ts">
import { onMounted, onBeforeUnmount, ref, computed, watch, reactive } from 'vue'

/** 后端基础地址：你现在用的是内网 IP */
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

/** ✅ 清空点图的“分界时间”：点击清空 -> since_ms */
const clearSinceMs = ref<number | null>(null)

/** ✅ 清空版本号：防止“清空前发出的旧请求回包”把图画回去 */
const clearEpoch = ref(0)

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
  ctx.fillStyle = '#ffffff'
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

  // 坐标标签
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
  ctx.fillText(coordKey.toUpperCase(), W - rightPad - 24, topPad + 10)
}

/** 左侧时间散点图（马里奥版） */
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

  // —— 没有数据：只画空坐标轴 —— //
  if (!history || history.length === 0) {
    drawAxes(ctx, W, H, leftPad, rightPad, topPad, bottomPad, -1, 1, coordKey)
    return
  }

  const sorted = [...history].sort((a, b) => a.t_ms - b.t_ms)

  const latest = sorted[sorted.length - 1]
  const latestTime = latest.t_ms
  const windowStart = latestTime - TIME_WINDOW_MS

  let visible = sorted.filter((p) => p.t_ms >= windowStart)
  if (visible.length === 0) visible = [latest]

  const values = visible.map((p) => (coordKey === 'x' ? p.x - CENTER : p.y - CENTER))
  const minVal = Math.min(...values)
  const maxVal = Math.max(...values)
  let maxAbs = Math.max(Math.abs(minVal), Math.abs(maxVal))
  if (maxAbs < 1) maxAbs = 1
  const vMin = -maxAbs
  const vMax = maxAbs

  drawAxes(ctx, W, H, leftPad, rightPad, topPad, bottomPad, vMin, vMax, coordKey)

  const plotW = W - leftPad - rightPad
  const plotH = H - topPad - bottomPad
  const denom = TIME_WINDOW_MS || 1

  ctx.globalAlpha = 0.85
  ctx.fillStyle = coordKey === 'x' ? '#4f9cff' : '#ff6b81'
  const radius = 2.5

  visible.forEach((p) => {
    let tRel = (p.t_ms - windowStart) / denom
    if (tRel < 0) tRel = 0
    if (tRel > 1) tRel = 1

    const xPix = leftPad + tRel * plotW

    const value = coordKey === 'x' ? p.x - CENTER : p.y - CENTER
    const yNorm = (value - vMin) / (vMax - vMin)
    const yPix = H - bottomPad - yNorm * plotH

    ctx.beginPath()
    ctx.arc(xPix, yPix, radius, 0, Math.PI * 2)
    ctx.fill()
  })

  // 最新点高亮
  const last = latest
  const lastValue = coordKey === 'x' ? last.x - CENTER : last.y - CENTER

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

/** ✅ 清空三张图（不影响数据库） */
async function clearCharts() {
  // ✅ 1) 版本号+1：让“清空前发出的请求回包”全部失效
  clearEpoch.value += 1

  // 2) 记录“清空时间点”，之后每次轮询都从这时刻开始取
  clearSinceMs.value = Date.now()

  // 3) 立刻把三张画面清掉（用户点击就看到效果）
  drawTimeChart(xCanvas.value, [], 'x')
  drawTimeChart(yCanvas.value, [], 'y')

  const pc = pointsCanvas.value
  if (pc) {
    const ctx = pc.getContext('2d')
    if (ctx) ctx.clearRect(0, 0, pc.width, pc.height)
  }

  // ✅ 4)（可选但更彻底）通知后端清空“实时缓存/队列”（不动数据库）
  try {
    await fetch(`${BACKEND_BASE}/realtime/clear`, { method: 'POST' })
  } catch (e) {
    console.error('POST /realtime/clear failed:', e)
  }
}

/** 主轮询：从后端取一次数据，更新三张图，然后根据 interval_ms 再约下一次 */
async function fetchAndDrawOnce() {
  try {
    // ✅ 记录本次请求开始时的 epoch，用于防旧回包
    const epochAtStart = clearEpoch.value

    const since = clearSinceMs.value
    const url =
      `${BACKEND_BASE}/coords_data?_=${Date.now()}` +
      (since ? `&since_ms=${encodeURIComponent(since)}` : '')

    const resp = await fetch(url, { cache: 'no-store' })
    if (!resp.ok) {
      timer = window.setTimeout(fetchAndDrawOnce, 1000)
      return
    }

    const data = (await resp.json()) as CoordsResp

    // ✅ 如果清空发生在请求发出之后：这就是旧回包，直接丢弃
    if (epochAtStart !== clearEpoch.value) {
      timer = window.setTimeout(fetchAndDrawOnce, 200)
      return
    }

    // 左边两个时间散点图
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

    const interval = data.interval_ms && data.interval_ms > 50 ? data.interval_ms : 200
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

/* ====================== 数据查看（tilt_batches） ====================== */

const viewerShow = ref(false)
const loadingList = ref(false)
const errorMsg = ref('')

const deviceCode = ref<string>('') // 可选过滤
const rangeValue = ref<[number, number] | null>(null)

type BatchListItem = {
  id: number
  device_code: string
  at_ms: number
  n_points: number
  interval_ms: number | null
  total_ms: number | null
  created_at: string
}

type BatchDetail = BatchListItem & {
  coords?: any
}

const listItems = ref<BatchListItem[]>([])
const selectedDetail = ref<any>(null)
const selectedTz = ref<string>('')

const realtime = ref(false)
let realtimeTimer: number | null = null

function openViewer() {
  viewerShow.value = true
  doQuery()
}

function rowKey(row: any) {
  return row.id
}

function fmtMs(ms: number) {
  if (!ms && ms !== 0) return ''
  const d = new Date(ms)
  const yyyy = d.getFullYear()
  const MM = String(d.getMonth() + 1).padStart(2, '0')
  const dd = String(d.getDate()).padStart(2, '0')
  const hh = String(d.getHours()).padStart(2, '0')
  const mm = String(d.getMinutes()).padStart(2, '0')
  const ss = String(d.getSeconds()).padStart(2, '0')
  const SSS = String(d.getMilliseconds()).padStart(3, '0')
  return `${yyyy}-${MM}-${dd} ${hh}:${mm}:${ss}.${SSS}`
}

const detailJson = computed(() => {
  if (!selectedDetail.value) return ''
  try {
    return JSON.stringify(selectedDetail.value, null, 2)
  } catch {
    return String(selectedDetail.value)
  }
})

const columns = computed(() => {
  return [
    {
      title: '时间',
      key: 'at_ms',
      width: 210,
      render: (row: any) => fmtMs(row.at_ms),
    },
    {
      title: '设备',
      key: 'device_code',
      width: 140,
    },
    {
      title: 'ID',
      key: 'id',
      width: 80,
    },
    {
      title: '点数',
      key: 'n_points',
      width: 80,
    },
  ]
})

const pagination = reactive({
  page: 1,
  pageSize: 10,
  showSizePicker: true,
  pageSizes: [10, 20, 30, 50, 100],
  'onUpdate:page': (p: number) => {
    pagination.page = p
  },
  'onUpdate:pageSize': (ps: number) => {
    pagination.pageSize = ps
    pagination.page = 1
  },
})

function rowProps(row: any) {
  return {
    style: {
      cursor: 'pointer',
      background: selectedDetail.value?.id === row.id ? 'rgba(24, 160, 88, 0.08)' : '',
    },
    onClick: () => loadDetail(row.id),
  }
}

async function loadLatest(n = 10) {
  errorMsg.value = ''
  loadingList.value = true
  selectedDetail.value = null

  try {
    const url = `${BACKEND_BASE}/batches/latest?n=${encodeURIComponent(n)}&_=${Date.now()}`
    const resp = await fetch(url, { cache: 'no-store' })

    if (!resp.ok) {
      errorMsg.value = `拉取最新失败：${resp.status} ${resp.statusText}`
      return
    }

    const json = await resp.json()
    listItems.value = (json?.items || []) as BatchListItem[]

    if (listItems.value.length === 0) {
      errorMsg.value = '最新数据：数据库暂无记录'
    }
  } catch (e: any) {
    errorMsg.value = `拉取最新异常：${String(e?.message || e)}`
  } finally {
    loadingList.value = false
  }
}

async function doQuery() {
  errorMsg.value = ''
  selectedDetail.value = null
  loadingList.value = true
  try {
    const url = `${BACKEND_BASE}/batches/latest?n=200&_=${Date.now()}`
    const resp = await fetch(url, { cache: 'no-store' })
    if (!resp.ok) {
      errorMsg.value = `查询失败：${resp.status} ${resp.statusText}`
      listItems.value = []
      return
    }
    const json = await resp.json()
    const items = (json?.items || []) as BatchListItem[]

    const dev = deviceCode.value.trim()
    const range = rangeValue.value

    let filtered = items

    if (dev) {
      filtered = filtered.filter((x) => x.device_code === dev)
    }
    if (range && range.length === 2) {
      const [start, end] = range
      filtered = filtered.filter((x) => x.at_ms >= start && x.at_ms <= end)
    }

    filtered.sort((a, b) => b.at_ms - a.at_ms)
    listItems.value = filtered
    if (filtered.length === 0) {
      errorMsg.value = '查询完成：暂无数据（条件过严或数据库为空）'
    }
  } catch (e: any) {
    errorMsg.value = `查询异常：${String(e?.message || e)}`
    listItems.value = []
  } finally {
    loadingList.value = false
  }
}

async function loadDetail(id: number) {
  errorMsg.value = ''
  selectedDetail.value = null
  try {
    const url = `${BACKEND_BASE}/batches/${encodeURIComponent(id)}?_=${Date.now()}`
    const resp = await fetch(url, { cache: 'no-store' })
    if (!resp.ok) {
      errorMsg.value = `拉取详情失败：${resp.status} ${resp.statusText}`
      return
    }
    const json = await resp.json()
    const item = (json?.item || json) as BatchDetail

    selectedTz.value = json?.tz || ''
    selectedDetail.value = {
      ...item,
      at_time: fmtMs(item.at_ms),
      created_at_time: item.created_at ? item.created_at : '',
    }
  } catch (e: any) {
    errorMsg.value = `拉取详情异常：${String(e?.message || e)}`
  }
}

watch(realtime, (v) => {
  if (realtimeTimer) {
    window.clearInterval(realtimeTimer)
    realtimeTimer = null
  }
  if (v) {
    realtimeTimer = window.setInterval(() => {
      if (viewerShow.value) loadLatest(10)
    }, 2000)
  }
})

watch(viewerShow, (show) => {
  if (!show) {
    realtime.value = false
    errorMsg.value = ''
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

.viewer-top {
  display: flex;
  gap: 10px;
  align-items: center;
  margin-bottom: 6px;
}

.viewer-body {
  display: flex;
  gap: 12px;
  align-items: stretch;
}

.viewer-left {
  flex: 1.2;
  min-width: 520px;
}

.viewer-right {
  flex: 1;
  min-width: 420px;
}

.empty-tip {
  margin-top: 12px;
  text-align: center;
  opacity: 0.6;
}

.detail-tip {
  opacity: 0.6;
  padding: 8px;
}

.detail-box {
  padding: 4px 2px;
}

.detail-meta {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 6px 10px;
  font-size: 12px;
}

.detail-pre {
  margin: 0;
  font-size: 12px;
  line-height: 1.35;
  white-space: pre-wrap;
  word-break: break-word;
}

.rt-label {
  font-size: 12px;
  opacity: 0.75;
}
</style>
