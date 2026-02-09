#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
墙体倾斜监测后端（FastAPI 前后端分离版）

功能一览：
  - GET  /ping           存活检测
  - GET  /coords_data    给前端：滑动窗口点 + 全部历史 + 建议轮询间隔
  - GET  /callback       OneNET/DMP URL 验证（按 token+nonce+msg 验签）
  - POST /callback       OneNET/DMP 数据推送入口（真实数据）
  - POST /sim_push       本地模拟推送入口（不验签）

注意：
  1. 要接真实平台数据，必须在 OneNET/DMP 控制台把回调 URL 配成：
       http://172.16.20.127:10014/callback
  2. 验签开关：
       - DMP_TOKEN 为空字符串 "" 时，直接跳过验签（开发调试用）
       - DMP_TOKEN 填上平台配置的 token 时，严格按 token+nonce+msg 验签
"""

import base64
import hashlib
import json
import logging
import os
import threading
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Deque, Dict, List, Optional, Tuple

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel

# ================== 基本配置 ==================

BASE_DIR = Path(__file__).resolve().parent
DMP_TOKEN: str = "######"

# 动画相关参数
MAX_POINTS: int = 20       # 右侧滑动窗口最大点数
DEFAULT_TOTAL_MS: int = 2000
MAX_HISTORY: int = 5000    # history 最大长度

# 允许跨域访问的前端地址（按需增减）
ALLOWED_ORIGINS: List[str] = [
    "http://172.16.20.127:5173",
    "http://localhost:5173",
]

# ---------- 日志配置 ----------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
)

# 业务日志
logger = logging.getLogger("wall_tilt_backend")

# 关闭 uvicorn 的 access log（不再刷 GET /coords_data 那些）
uvicorn_access_logger = logging.getLogger("uvicorn.access")
uvicorn_access_logger.disabled = True

logger.info(
    "==== 后端启动：DMP_TOKEN %s ====",
    "已配置" if DMP_TOKEN else "为空（跳过验签）"
)

# ================== 签名工具 & 坐标转换 ==================


def calc_signature(msg: str, nonce: str, token: str) -> str:
    """
    OneNET/DMP 签名算法：
        signature = Base64( MD5( token + nonce + msg ) )
    """
    raw = (token + nonce + msg).encode("utf-8")
    md5_bytes = hashlib.md5(raw).digest()
    b64 = base64.b64encode(md5_bytes).decode("utf-8")
    return b64


def verify_signature(
    msg: Optional[str],
    nonce: Optional[str],
    signature: Optional[str],
) -> bool:
    """
    验签逻辑：
      - 如果 DMP_TOKEN 为空则直接放行（开发调试用）
      - 否则按照 token + nonce + msg 重新计算签名，并与请求中的 signature 对比
    """
    if not DMP_TOKEN:
        # 调试模式下，跳过验签
        return True

    if msg is None or nonce is None or signature is None:
        return False

    local_sig = calc_signature(msg, nonce, DMP_TOKEN)
    return local_sig == signature


def hex_to_coordinate(hex_str: str) -> Tuple[int, int]:
    """
    将 4 位十六进制字符串转换为 (x, y)，映射到 0~127 的 128×128 网格。

      - 16 bit 拆为 bits[0..15]
      - x: [bits[13]] + bits[0:6]
      - y: [bits[12]] + bits[6:12]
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


# ================== Pydantic 模型 ==================


class CoordsData(BaseModel):
    points: List[Dict]
    interval_ms: int
    history: List[Dict]


class CallbackBody(BaseModel):
    msg: str
    signature: Optional[str] = None
    nonce: Optional[str] = None
    time: Optional[int] = None
    id: Optional[str] = None


class SimPushBody(BaseModel):
    """本地模拟推送用，不验签"""
    value: str
    at: Optional[int] = None


# ================== 实时点动画缓冲类 ==================


class RealtimePointAnimator:
    """
    维护右侧滑动窗口点 + 全局历史点，并根据平台推送的 at 时间生成均匀分布的时间戳。

    属性：
      - visible_points: 当前窗口可见点（滑动窗口，最多 max_points 个）
      - pending_points: 当前批待逐个加入窗口的点（带 t_ms）
      - history_points: 全局历史轨迹（最多 max_history 个）
      - interval_ms: 当前批点之间的建议前端轮询间隔
      - prev_at_ms: 上一批推送的 at（毫秒）
    """

    def __init__(
        self,
        max_points: int = MAX_POINTS,
        default_total_ms: int = DEFAULT_TOTAL_MS,
        max_history: int = MAX_HISTORY,
    ) -> None:
        self.max_points = max_points
        self.default_total_ms = default_total_ms
        self.max_history = max_history

        # 当前屏幕可见点（滑动窗口）
        # deque[{"x": int, "y": int, "t_ms": int}]
        self.visible_points: Deque[Dict] = deque()

        # 当前批待加入点
        # list[{"x": int, "y": int, "t_ms": int}]
        self.pending_points: List[Dict] = []
        self.pending_index: int = 0

        # 全部历史点（不消失，用于画 x(t)、y(t)）
        # list[{"x": int, "y": int, "t_ms": int}]
        self.history_points: List[Dict] = []

        # 当前这一批的单点时间间隔（毫秒）
        self.interval_ms: int = 200

        # 上一批的 at（毫秒）
        self.prev_at_ms: Optional[int] = None

        self.lock = threading.Lock()

    @staticmethod
    def datetime_from_ms(ms: int) -> datetime:
        return datetime.utcfromtimestamp(ms / 1000.0)

    @staticmethod
    def _decode_value_hex(value_hex: str) -> Tuple[Dict, List[str]]:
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

    def update_batch_from_value(self, value_hex: str, at_ms: Optional[int]) -> None:
        """
        收到一批新的数据（一次回调）时调用：

          - 解析出这一批的全部点 coords；
          - 用本批 at 与 prev_at_ms 计算 total_ms；
          - interval_ms = total_ms / 本批点数；
          - 根据时间区间为本批点生成均匀分布的 t_ms；
          - 把本批点写入 pending_points（等待 /coords_data 逐个加入窗口）。
        """
        inner, hex_list = self._decode_value_hex(value_hex)
        logger.info("value 内部 JSON: %s", inner)

        coords: List[Dict] = []
        for h in hex_list:
            h = str(h).strip().upper()
            if len(h) != 4:
                continue
            try:
                x, y = hex_to_coordinate(h)
                coords.append({"x": x, "y": y})
            except Exception:
                logger.exception("解析坐标失败 hex=%s", h)
                continue

        if not coords:
            logger.warning("本批数据中没有有效坐标点")
            return

        with self.lock:
            # 一批最多 max_points 个点（一般就是 20）
            coords = coords[: self.max_points]
            n = len(coords)

            # 1. 计算 total_ms
            total_ms = self.default_total_ms
            if isinstance(at_ms, int) and isinstance(self.prev_at_ms, int):
                delta_ms = at_ms - self.prev_at_ms
                if delta_ms > 0:
                    total_ms = delta_ms

            # 2. 计算 batch 起始时间
            if (
                isinstance(at_ms, int)
                and isinstance(self.prev_at_ms, int)
                and at_ms > self.prev_at_ms
            ):
                start_ms = self.prev_at_ms
            elif isinstance(at_ms, int):
                start_ms = at_ms - total_ms
            else:
                # 没有 at_ms，就用当前时间附近
                now_ms = int(datetime.utcnow().timestamp() * 1000)
                start_ms = now_ms - total_ms
                at_ms = now_ms

            # 更新 prev_at_ms
            self.prev_at_ms = at_ms

            # 3. 单点间隔 interval_ms（用于前端轮询间隔）
            if n > 0:
                interval_ms = int(total_ms / n)
            else:
                interval_ms = self.default_total_ms

            if interval_ms < 50:
                interval_ms = 50

            self.interval_ms = interval_ms

            # 4. 为本批每个点生成 t_ms（均匀铺在 (start_ms, at_ms] 之间）
            if n > 0:
                dt = float(total_ms) / float(n)
            else:
                dt = float(total_ms)

            batch_points: List[Dict] = []
            for idx, c in enumerate(coords):
                t_ms = int(start_ms + (idx + 1) * dt)
                batch_points.append(
                    {
                        "x": c["x"],
                        "y": c["y"],
                        "t_ms": t_ms,
                    }
                )

            # 5. 覆盖 pending，等待 /coords_data 逐个加入窗口
            self.pending_points = batch_points
            self.pending_index = 0

            logger.info(
                "新批数据：点数=%d, total_ms=%d, interval_ms=%d, start_ms=%d, at_ms=%d",
                n,
                total_ms,
                self.interval_ms,
                start_ms,
                at_ms,
            )

    def get_state(self) -> Tuple[List[Dict], int, List[Dict]]:
        """
        被 /coords_data 调用：

          - 先从 pending 取 1 个点加入 visible 和 history；
          - visible 超过 max_points 时，从左侧丢掉最老点；
          - history 超过 max_history 时，从左侧丢掉最老点；
          - 再对 visible 做颜色分层；
          - 返回：
              visible_colored: 当前窗口点（含颜色、size）
              interval_ms: 当前批的单点间隔
              history_export: 所有历史点 [{t_ms, x, y}, ...]
        """
        with self.lock:
            # 1. 从 pending 中取出 1 个新点（如果还有）
            if self.pending_index < len(self.pending_points):
                new_pt = self.pending_points[self.pending_index]
                self.pending_index += 1

                # 加入滑动窗口
                self.visible_points.append(new_pt)
                while len(self.visible_points) > self.max_points:
                    self.visible_points.popleft()

                # 加入历史轨迹
                self.history_points.append(new_pt)
                if len(self.history_points) > self.max_history:
                    self.history_points.pop(0)

            visible_list = list(self.visible_points)
            history_list = list(self.history_points)
            interval_ms = self.interval_ms

        # 2. 可见点上色（滑动窗口内部按新旧）
        n = len(visible_list)
        if n == 0:
            return [], interval_ms, []

        q1 = n // 4
        q2 = n // 2
        q3 = (3 * n) // 4

        visible_colored: List[Dict] = []
        for idx, p in enumerate(visible_list):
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

            visible_colored.append(
                {
                    "x": p["x"],
                    "y": p["y"],
                    "color": color,
                    "size": size,
                }
            )

        history_export: List[Dict] = []
        for p in history_list:
            history_export.append(
                {
                    "t_ms": p["t_ms"],
                    "x": p["x"],
                    "y": p["y"],
                }
            )

        return visible_colored, interval_ms, history_export

    def debug_state(self) -> Dict:
        """
        给日志用的调试信息：当前可见点数、历史点数、剩余待加入点数、最后一个点。
        """
        with self.lock:
            visible_len = len(self.visible_points)
            history_len = len(self.history_points)
            pending_left = len(self.pending_points) - self.pending_index
            last = self.history_points[-1] if self.history_points else None

        return {
            "visible_len": visible_len,
            "history_len": history_len,
            "pending_left": pending_left,
            "last": last,
        }


# ================== FastAPI 应用 & 路由 ==================


app = FastAPI(
    title="Wall Tilt Monitor Backend",
    description="墙体倾斜监测后端服务（FastAPI 前后端分离版）",
    version="1.0.0",
)

# CORS，允许前端访问
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 全局动画缓冲
ANIMATOR = RealtimePointAnimator()


@app.get("/ping")
async def ping() -> Dict[str, bool]:
    """存活检测"""
    return {"ok": True}


@app.get("/coords_data", response_model=CoordsData)
async def coords_data() -> CoordsData:
    """
    返回前端绘图用的数据：

      - points: 右侧滑动窗口中的点（带颜色和 size）
      - interval_ms: 建议前端下一次轮询的间隔
      - history: 全部历史点（用于 x(t)、y(t)）
    """
    points, interval_ms, history = ANIMATOR.get_state()

    # 有历史数据时打印一下当前窗口情况，方便你盯着看
    if history:
        logger.info(
            "coords_data: visible=%d, history=%d, interval_ms=%d",
            len(points),
            len(history),
            interval_ms,
        )

    return CoordsData(points=points, interval_ms=interval_ms, history=history)


@app.get("/callback", response_class=PlainTextResponse)
async def callback_verify(
    msg: Optional[str] = Query(default=None),
    nonce: Optional[str] = Query(default=None),
    signature: Optional[str] = Query(default=None),
) -> str:
    """
    URL 验证：
      平台会 GET /callback?msg=xxx&nonce=yyy&signature=zzz
      验签通过则原样返回 msg
    """
    logger.info("收到 URL 验证: msg=%s, nonce=%s, signature=%s", msg, nonce, signature)

    if verify_signature(msg, nonce, signature):
        logger.info("URL 验证通过")
        return msg or ""

    logger.warning("URL 验证失败")
    raise HTTPException(status_code=403, detail="signature error")


@app.post("/callback")
async def callback_push(body: CallbackBody):
    """
    数据推送入口（给 OneNET/DMP 用）：

      请求体形如：
        {
          "msg": "...业务 JSON 字符串...",
          "signature": "...",
          "nonce": "...",
          "time": 1700000000000,
          "id": "xxxx"
        }

      其中 msg 解开后是：
        {"value":"......","at": 1700000000000, ... }
    """
    logger.info(
        "收到数据推送: id=%s, time=%s, has_msg=%s",
        body.id,
        body.time,
        bool(body.msg),
    )
    logger.info("原始回调 body: %s", body.dict())

    if not verify_signature(body.msg, body.nonce, body.signature):
        logger.warning("数据推送验签失败 id=%s time=%s", body.id, body.time)
        # 仍然返回 200，方便平台不一直重试
        return JSONResponse(
            status_code=200,
            content={"received": False, "error": "bad signature"},
        )

    try:
        biz_data = json.loads(body.msg)
    except Exception:
        logger.exception("解析 msg 业务 JSON 失败")
        return JSONResponse(
            status_code=200,
            content={"received": False, "error": "bad msg json"},
        )

    logger.info("业务数据 biz_data: %s", biz_data)

    value_hex = biz_data.get("value")
    at_ms = biz_data.get("at")

    # 将 at_ms 转成 int（如果是字符串）
    if isinstance(at_ms, str):
        try:
            at_ms = int(at_ms)
        except ValueError:
            at_ms = None

    logger.info(
        "业务 value_hex 预览: %s",
        value_hex[:80] if isinstance(value_hex, str) else str(value_hex),
    )

    # 更新动画缓冲
    if isinstance(value_hex, str):
        try:
            ANIMATOR.update_batch_from_value(value_hex, at_ms)
            debug = ANIMATOR.debug_state()
            logger.info(
                "[动画状态] visible=%d, history=%d, pending_left=%d, last=%s",
                debug["visible_len"],
                debug["history_len"],
                debug["pending_left"],
                debug["last"],
            )
            return {"received": True}
        except Exception:
            logger.exception("处理点数据出错")
            return JSONResponse(
                status_code=200,
                content={"received": False, "error": "update_batch error"},
            )
    else:
        logger.warning("业务数据中没有 value 字段或不是字符串")
        return JSONResponse(
            status_code=200,
            content={"received": False, "error": "no value field"},
        )


@app.post("/sim_push")
async def sim_push(body: SimPushBody):
    """
    本地模拟推送入口（不验签）：
      - 你可以写一个简单脚本往这里 POST JSON：
        {
          "value": "......",   # 和 msg 里 value_hex 同格式
          "at": 1700000000000  # 可选
        }
      - 便于在没有平台的情况下，单独调前端显示效果。
    """
    logger.info("收到本地模拟推送 raw body: %s", body.dict())
    try:
        ANIMATOR.update_batch_from_value(body.value, body.at)
        debug = ANIMATOR.debug_state()
        logger.info(
            "[sim_push 动画状态] visible=%d, history=%d, pending_left=%d, last=%s",
            debug["visible_len"],
            debug["history_len"],
            debug["pending_left"],
            debug["last"],
        )
        return {"received": True}
    except Exception:
        logger.exception("sim_push 处理点数据出错")
        return JSONResponse(
            status_code=500,
            content={"received": False, "error": "sim_push error"},
        )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "api:app",
        host="0.0.0.0",
        port=10014,
        reload=True,
        access_log=False,   # 再关一遍 access_log 双保险
    )
