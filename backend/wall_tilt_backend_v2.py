#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
http_server_plot.py  （canvas + 每批和上一批计算间隔 + 滑动窗口 20 点）

功能：
  1）OneNET/DMP 回调接口：
      - GET  /callback?msg=...&nonce=...&signature=...   URL 校验（验签成功则原样返回 msg）
      - POST /callback                                     数据推送（验签 + 业务 JSON 解析）

  2）value 为十六进制字符串，内部是 JSON：
        {"dev":"WALLPLUMB_000","t":"26-01-22 15:51:38","v":[...],"c":20}
      从 "v" 数组中提取 4 位十六进制串，转成 (x,y) ∈ [0,127]×[0,127]。

  3）动画逻辑：
      - 后端维护一个全局“可见点队列”，最多 20 个点（滑动窗口）；
      - 每收到一批数据：
            * 解析出这一批的全部点（一般是 20 个）；
            * 用当前批的 at 与上一批的 at 计算 total_ms：
                  total_ms = at_curr - at_prev
                  如果 <= 0 或缺失，则用 default_total_ms 兜底；
            * 这一批的单点间隔 interval_ms = total_ms / 本批点数；
            * 把这一批点作为“待显示队列 pending”，暂时不立刻全部加入可见队列；
      - 前端每次调 GET /coords_data：
            * 从 pending 中取出 1 个新点，加入“可见点队列”尾部；
            * 如果长度 > 20，就从头部弹出最老的一个点；
            * 返回当前可见点（最多 20 个）+ 当前 interval_ms；
      - 颜色表示“相对新旧”：在当前窗口内部，
            * 最老 1/4：黑
            * 1/4~1/2：灰
            * 1/2~3/4：蓝
            * 最新 1/4：红

  4）可视化接口（内网浏览器用）：
      - GET /view         返回 HTML 页面，两个 canvas：
            * gridCanvas   画固定 128×128 网格（只画一次）
            * pointsCanvas 每次调用 /coords_data，按 interval_ms 刷新点层
      - GET /coords_data  返回当前“应该亮”的点和 interval_ms
      - GET /ping         存活检测

监听地址：
      host = "172.16.20.127"
      port = 10014
"""

import base64
import hashlib
import json
import threading
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs


# ================== 在这里填写你在平台配置的 token ==================
DMP_TOKEN = "######"


# ================== OneNET 签名验证 ==================

def calc_signature(msg: str, nonce: str, token: str) -> str:
    """
    signature = Base64( MD5( token + nonce + msg ) )
    """
    raw = (token + nonce + msg).encode("utf-8")
    md5_bytes = hashlib.md5(raw).digest()
    b64 = base64.b64encode(md5_bytes).decode("utf-8")
    return b64


def verify_signature(msg: str | None, nonce: str | None, signature: str | None) -> bool:
    """
    验签：
      - 如果 DMP_TOKEN 为空，直接返回 True（相当于跳过验签）
      - 否则按 token + nonce + msg 算出本地 signature，对比请求中的 signature
    """
    if not DMP_TOKEN:
        return True

    if msg is None or nonce is None or signature is None:
        return False

    local_sig = calc_signature(msg, nonce, DMP_TOKEN)
    return local_sig == signature


# ================== 坐标转换 ==================

def hex_to_coordinate(hex_str: str):
    """
    将 4 位十六进制字符串转换为 (x, y)，映射到 0~127 的 128×128 网格。
      - 16 bit 拆为 bits[0..15]
      - x: [bits[13]] + bits[0..5]
      - y: [bits[12]] + bits[6..11]
    """
    hex_str = hex_str.strip()
    if len(hex_str) != 4:
        raise ValueError(f"hex length != 4: {hex_str}")

    val = int(hex_str, 16)
    bits = [(val >> i) & 1 for i in range(16)]

    x_bits = [bits[13]] + bits[0:6]
    x = sum(x_bits[i] << i for i in range(7))

    y_bits = [bits[12]] + bits[6:12]
    y = sum(y_bits[i] << i for i in range(7))

    x = max(0, min(x, 127))
    y = max(0, min(y, 127))
    return x, y


# ================== 实时点动画缓冲（滑动窗口 20 点） ==================

class RealtimePointAnimator:
    """
    动画逻辑：
      - self.visible_points：一个 deque，保存“当前屏幕上可见”的点，最多 max_points=20 个（滑动窗口）。
      - self.pending_points：当前批待逐个加入的点列表。
      - 每次 /coords_data：
            * 如果 pending 中还有点，拿一个加入 visible；若长度>max_points，弹出最老的一个；
            * 然后返回 visible 中所有点，加上 interval_ms。
      - interval_ms 对每一批单独计算：当前批 at - 上一批 at 再 / 本批点数。
    """

    def __init__(self, max_points: int = 20, default_total_ms: int = 2000):
        self.max_points = max_points
        self.default_total_ms = default_total_ms

        # 当前屏幕上可见点（滑动窗口，最多 max_points）
        # deque[{"x": int, "y": int}]
        self.visible_points = deque()

        # 当前批待加入的点
        # list[{"x": int, "y": int}]
        self.pending_points = []
        self.pending_index = 0

        # 当前这一批的单点时间间隔（毫秒）
        self.interval_ms = 200

        # 上一批的 at（毫秒）
        self.prev_at_ms = None

        self.lock = threading.Lock()

    @staticmethod
    def datetime_from_ms(ms: int) -> datetime:
        return datetime.utcfromtimestamp(ms / 1000.0)

    def _decode_value_hex(self, value_hex: str):
        """
        value_hex 是十六进制字符串，内部是 JSON：
          {"dev":"WALLPLUMB_000","t":"26-01-22 15:51:38","v":[...],"c":20}
        我们只关心 v 数组。
        """
        raw_bytes = bytes.fromhex(value_hex)
        decoded_str = raw_bytes.decode("utf-8")
        inner = json.loads(decoded_str)

        if "v" not in inner or not isinstance(inner["v"], list):
            raise ValueError("value JSON 中缺少 v 数组")

        return inner, inner["v"]

    def update_batch_from_value(self, value_hex: str, at_ms: int | None):
        """
        收到一批新的数据（一个 callback）时调用：
          - 解析出这一批的全部点 coords；
          - 用本批 at 与上一批 prev_at_ms 计算 total_ms；
          - interval_ms = total_ms / 本批点数，作为这一批的单点间隔；
          - 把这一批点放入 pending_points，等待 /coords_data 逐个加入 visible_points。
        """
        # 1. 解析 hex -> coords
        inner, hex_list = self._decode_value_hex(value_hex)
        coords = []
        for h in hex_list:
            h = str(h).strip().upper()
            if len(h) != 4:
                continue
            try:
                x, y = hex_to_coordinate(h)
                coords.append({"x": x, "y": y})
            except Exception:
                continue

        if not coords:
            return

        with self.lock:
            # 限制一批最多 max_points 个点
            coords = coords[: self.max_points]
            n = len(coords)

            # 2. 计算这一批的总时间跨度 total_ms
            total_ms = self.default_total_ms
            if isinstance(at_ms, int) and isinstance(self.prev_at_ms, int):
                delta_ms = at_ms - self.prev_at_ms
                if delta_ms > 0:
                    total_ms = delta_ms

            # 更新 prev_at_ms
            if isinstance(at_ms, int):
                self.prev_at_ms = at_ms

            # 3. 计算这一批的单点间隔 interval_ms
            if n > 0:
                interval_ms = int(total_ms / n)
            else:
                interval_ms = self.default_total_ms

            # 下限保护，避免过快闪烁
            if interval_ms < 50:
                interval_ms = 50

            self.interval_ms = interval_ms

            # 4. 把当前批作为待加入队列
            self.pending_points = coords
            self.pending_index = 0

    def get_visible_points_and_interval(self):
        """
        每次前端 GET /coords_data 时调用：
          - 如果 pending 中还有点，取 1 个加入 visible；
          - 若 visible 超过 max_points，弹出最老的点；
          - 然后根据 visible 的长度做颜色分层，返回 points + interval_ms。
        """
        with self.lock:
            # 1. 先从 pending 中拿一个点加入 visible（如果还有）
            if self.pending_index < len(self.pending_points):
                new_pt = self.pending_points[self.pending_index]
                self.pending_index += 1

                self.visible_points.append(new_pt)
                # 滑动窗口：最多 max_points 个点
                while len(self.visible_points) > self.max_points:
                    self.visible_points.popleft()

            # 2. 组装当前可见点
            pts_list = list(self.visible_points)
            n = len(pts_list)
            interval_ms = self.interval_ms

        if n == 0:
            return [], interval_ms

        # 3. 颜色逻辑（在当前窗口内部按新旧划分）：
        #   最老 1/4：黑色
        #   1/4~1/2：灰色
        #   1/2~3/4：蓝色
        #   最新 1/4：红色
        q1 = n // 4
        q2 = n // 2
        q3 = (3 * n) // 4

        result = []
        for idx, p in enumerate(pts_list):
            if idx < q1:
                color = "#000000"  # 黑（最老）
                size = 4
            elif idx < q2:
                color = "#888888"  # 灰
                size = 4
            elif idx < q3:
                color = "#0000FF"  # 蓝
                size = 4
            else:
                color = "#FF0000"  # 红（最新）
                size = 5

            result.append({
                "x": p["x"],
                "y": p["y"],
                "color": color,
                "size": size,
            })

        return result, interval_ms


ANIMATOR = RealtimePointAnimator()


# ================== HTTP 处理器 ==================

class PlotCallbackHandler(BaseHTTPRequestHandler):
    # 静音默认 access log（不打印每一行 GET），避免刷屏
    def log_message(self, format, *args):
        return

    def _send_plain(self, status: int, text: str):
        data = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_html(self, status: int, html: str):
        data = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_json(self, status: int, obj):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    # --------- GET：/ping /coords_data /view /callback(URL 验证) ---------

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query or "")

        if path == "/ping":
            self._send_json(200, {"ok": True})
            return

        if path == "/coords_data":
            points, interval_ms = ANIMATOR.get_visible_points_and_interval()
            self._send_json(200, {
                "points": points,
                "interval_ms": interval_ms,
            })
            return

        if path in ("/", "/view"):
            # 两个 canvas：一个网格固定，一个点层按 interval_ms 刷新
            html = """
<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <title>墙体倾斜监测 - 实时点图（滑动窗口 20 点）</title>
  <style>
    body {
      background-color: #FFFFFF;
      color: #333333;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, "Noto Sans", "PingFang SC", "Microsoft YaHei", sans-serif;
      text-align: center;
      margin: 0;
      padding: 20px;
    }
    h1 { margin-bottom: 10px; }
    .wrapper {
      display: inline-block;
      position: relative;
      border: 1px solid #dddddd;
      padding: 10px;
      border-radius: 4px;
      background: #fafafa;
    }
    canvas {
      display: block;
    }
    #gridCanvas, #pointsCanvas {
      position: absolute;
      left: 0;
      top: 0;
    }
    .note {
      margin-top: 540px;
      font-size: 13px;
      color: #666666;
    }
  </style>
</head>
<body>
  <h1>墙体倾斜实时监测点图（滑动窗口最多 20 点）</h1>
  <div class="wrapper">
    <canvas id="gridCanvas" width="512" height="512"></canvas>
    <canvas id="pointsCanvas" width="512" height="512"></canvas>
  </div>
  <div class="note">
    坐标网格固定不动；设备每次上报一批点，后端按“本批 at − 上一批 at”计算这一批的单点间隔，<br/>
    点按该间隔依次加入窗口，窗口最多保留 20 个点，多出的从最老开始丢弃。当前窗口内部按黑 → 灰 → 蓝 → 红表示先后顺序。
  </div>

  <script>
    const GRID_SIZE = 128;         // x,y 都是 0-127
    const CANVAS_SIZE = 512;       // 512 像素，对应 128 单位（每单位 4 像素）
    const SCALE = CANVAS_SIZE / (GRID_SIZE - 1);

    function coordToPixel(x, y) {
      const px = x * SCALE;
      const py = CANVAS_SIZE - 1 - y * SCALE;  // y 轴向上
      return { x: px, y: py };
    }

    function drawGridOnce() {
      const gridCanvas = document.getElementById('gridCanvas');
      const ctx = gridCanvas.getContext('2d');

      // 白底
      ctx.fillStyle = '#FFFFFF';
      ctx.fillRect(0, 0, CANVAS_SIZE, CANVAS_SIZE);

      // 画网格线（每 16 单位一格）
      ctx.strokeStyle = '#CCCCCC';
      ctx.lineWidth = 1;
      ctx.globalAlpha = 1.0;

      for (let i = 0; i < GRID_SIZE; i += 16) {
        const x = i * SCALE;
        ctx.beginPath();
        ctx.moveTo(x, 0);
        ctx.lineTo(x, CANVAS_SIZE);
        ctx.stroke();

        const y = i * SCALE;
        ctx.beginPath();
        ctx.moveTo(0, CANVAS_SIZE - 1 - y);
        ctx.lineTo(CANVAS_SIZE, CANVAS_SIZE - 1 - y);
        ctx.stroke();
      }

      // 画边框
      ctx.strokeStyle = '#000000';
      ctx.lineWidth = 1.2;
      ctx.strokeRect(0.5, 0.5, CANVAS_SIZE - 1, CANVAS_SIZE - 1);

      // 简单的坐标轴标签
      ctx.fillStyle = '#333333';
      ctx.font = '12px "Microsoft YaHei", sans-serif';
      ctx.fillText('0,0', 4, CANVAS_SIZE - 6);
      ctx.fillText('127,127', CANVAS_SIZE - 70, 16);
    }

    async function fetchAndDrawOnce() {
      const pointsCanvas = document.getElementById('pointsCanvas');
      const ctx = pointsCanvas.getContext('2d');

      let nextDelay = 200;

      try {
        const resp = await fetch('/coords_data?_=' + Date.now(), { cache: 'no-store' });
        if (resp.ok) {
          const data = await resp.json();
          const pts = data.points || [];
          const interval_ms = data.interval_ms || 200;
          nextDelay = interval_ms > 0 ? interval_ms : 200;

          // 清空点层
          ctx.clearRect(0, 0, CANVAS_SIZE, CANVAS_SIZE);

          // 画当前窗口内的所有点
          for (const p of pts) {
            const pos = coordToPixel(p.x, p.y);
            ctx.beginPath();
            ctx.arc(pos.x, pos.y, p.size || 3, 0, Math.PI * 2, false);
            ctx.fillStyle = p.color || '#000000';
            ctx.globalAlpha = 0.95;
            ctx.fill();
          }
        }
      } catch (e) {
        nextDelay = 200;  // 出错时用一个兜底间隔
      }

      // 下次刷新时间 = interval_ms（这一批点之间的间隔）
      setTimeout(fetchAndDrawOnce, nextDelay);
    }

    window.onload = function () {
      drawGridOnce();
      fetchAndDrawOnce();
    };
  </script>
</body>
</html>
"""
            self._send_html(200, html)
            return

        if path == "/callback":
            # URL 验证：GET /callback?msg=...&nonce=...&signature=...
            msg = qs.get("msg", [None])[0]
            nonce = qs.get("nonce", [None])[0]
            signature = qs.get("signature", [None])[0]

            print("收到 GET /callback(URL 验证)：", self.path)
            print("  msg =", msg)
            print("  nonce =", nonce)
            print("  signature =", signature)

            if verify_signature(msg, nonce, signature):
                print("URL 验证通过，返回 msg。")
                self._send_plain(200, msg or "")
            else:
                print("URL 验证失败。")
                self._send_plain(403, "signature error")
            return

        self.send_response(404)
        self.end_headers()

    # --------- POST：/callback 数据推送 ---------

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path != "/callback":
            self.send_response(404)
            self.end_headers()
            return

        content_len = int(self.headers.get("Content-Length") or "0")
        raw_body = self.rfile.read(content_len).decode("utf-8")

        print("收到 POST /callback，原始 body：", raw_body)

        try:
            body_json = json.loads(raw_body)
        except Exception as e:
            print("解析 body JSON 失败：", e)
            self._send_json(400, {"received": False, "error": "invalid json"})
            return

        msg_str = body_json.get("msg")
        signature = body_json.get("signature")
        nonce = body_json.get("nonce")
        time_ms = body_json.get("time")
        push_id = body_json.get("id")

        if not verify_signature(msg_str, nonce, signature):
            print(f"数据推送验签失败，id = {push_id}, time = {time_ms}")
            self._send_json(200, {"received": False, "error": "bad signature"})
            return

        print(f"数据推送验签通过，id = {push_id} time = {time_ms}")

        try:
            biz_data = json.loads(msg_str)
        except Exception as e:
            print("解析 msg 业务 JSON 失败：", e)
            self._send_json(200, {"received": False, "error": "bad msg json"})
            return

        print("业务数据：", biz_data)

        value_hex = biz_data.get("value")
        at_ms = biz_data.get("at")

        # 将 at_ms 转成 int（如果是字符串）
        if isinstance(at_ms, str):
            try:
                at_ms = int(at_ms)
            except ValueError:
                at_ms = None

        # 更新动画缓冲（把这一批放进 pending，等待逐个加入窗口）
        if isinstance(value_hex, str):
            try:
                ANIMATOR.update_batch_from_value(value_hex, at_ms)
                print("[动画] 新的一批点已进入 pending，将按 interval_ms 逐个加入窗口（最多 20 个）。")
            except Exception as e:
                print("处理点数据出错：", e)

        # 平台只关心 HTTP 200，这里回个简单 JSON
        self._send_json(200, {"received": True})


# ================== 启动服务器 ==================

def main():
    host = "172.16.20.127"
    port = 10014

    server_addr = (host, port)
    httpd = ThreadingHTTPServer(server_addr, PlotCallbackHandler)

    print(f"HTTP callback server（滑动窗口 20 点版）已启动，监听 {host}:{port}")
    print("  - POST /callback    接收平台推送，更新 pending 批数据及 interval_ms")
    print("  - GET  /callback    平台 URL 验证（自动回 msg）")
    print("  - GET  /view        内网页面，canvas 绘制网格+滑动窗口点")
    print("  - GET  /coords_data 点数据 + interval_ms，前端按这一批的单点间隔刷新")
    print("  - GET  /ping        存活检测")

    httpd.serve_forever()


if __name__ == "__main__":
    main()
