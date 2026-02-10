#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
墙体倾斜监测后端（FastAPI + PostgreSQL）

提供：
- GET  /ping
- GET  /db_ping
- GET  /coords_data                     # 实时前端（逐点动画：points + history）
- POST /coords_clear                    # ✅ 清空实时点图缓冲（不清 DB）
- GET  /coords_clear                    # ✅ 兼容用 GET 清空
- GET  /callback                        # OneNET/DMP URL 验证
- POST /callback                        # OneNET/DMP 推送入口（写 DB + 喂给动画缓冲）
- POST /sim_push                        # 本地模拟推送（写 DB + 喂给动画缓冲）

批数据查看（给“数据查看弹窗”）：
- GET  /batches/latest?n=10&device_code=xxx
- GET  /batches/query?start_ms=...&end_ms=...&device_code=...&page=1&page_size=20
- GET  /batches/list   (query 的别名，兼容旧前端)
- GET  /batches/search (query 的别名，兼容旧前端)
- GET  /batches/{id}

关键：/coords_data 使用“Animator（pending -> step）”，所以能平滑逐点出现。
"""

import base64
import hashlib
import json
import logging
import os
import threading
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Deque, Dict, List, Optional, Tuple

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

try:
    from zoneinfo import ZoneInfo  # py3.9+
except Exception:  # pragma: no cover
    ZoneInfo = None  # type: ignore


# ================== 基本配置 ==================

# OneNET/DMP token（为空字符串则跳过验签）
DMP_TOKEN: str = os.getenv("DMP_TOKEN", "").strip()

# DB 配置
DB_HOST = os.getenv("DB_HOST", "127.0.0.1")
DB_PORT = int(os.getenv("DB_PORT", "5432"))
DB_NAME = os.getenv("DB_NAME", "wall_tilt")
DB_USER = os.getenv("DB_USER", "displacement_monitoring")

# ✅ 你想“写到代码里面”：直接在这里填密码即可
#    仍支持环境变量 DB_PASSWORD 覆盖（优先用环境变量）
DB_PASSWORD = os.getenv("DB_PASSWORD", "").strip()  # ← 改成你的真实密码

# 前端 CORS（按需改）
ALLOWED_ORIGINS: List[str] = [
    "http://172.16.20.127:5173",
    "http://localhost:5173",
]


# 实时点图参数
MAX_POINTS: int = 20
MAX_HISTORY: int = 5000

DEFAULT_INTERVAL_MS: int = 200
DEFAULT_TOTAL_MS: int = 2000

# /coords_data 从 DB “可选回补”时会用到（一般用不到，因为我们靠 animator）
HISTORY_BATCH_LIMIT: int = 400

# 时区
APP_TZ = os.getenv("APP_TZ", "").strip()  # e.g. Asia/Shanghai / Europe/Zurich
SYSTEM_TZ = os.getenv("TZ", "").strip()
TZ_NAME = APP_TZ or SYSTEM_TZ or "UTC"


# ================== 日志 ==================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
)
logger = logging.getLogger("wall_tilt_backend")

logger.info("==== 后端启动：DMP_TOKEN %s ====", "已配置" if DMP_TOKEN else "为空（跳过验签）")
logger.info(
    "==== DB: host=%s port=%s name=%s user=%s password=%s ====",
    DB_HOST, DB_PORT, DB_NAME, DB_USER, "***" if DB_PASSWORD else "(empty)",
)
logger.info("==== TZ: %s ====", TZ_NAME)


# ================== 工具函数 ==================

def _get_tzinfo():
    if ZoneInfo is None:
        return timezone.utc
    try:
        return ZoneInfo(TZ_NAME)
    except Exception:
        return timezone.utc


TZINFO = _get_tzinfo()


def now_ms() -> int:
    return int(datetime.now(tz=timezone.utc).timestamp() * 1000)


def ms_to_dt(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).astimezone(TZINFO)


def ms_to_str(ms: int) -> str:
    dt = ms_to_dt(ms)
    return dt.strftime("%Y-%m-%d %H:%M:%S.") + f"{int(dt.microsecond/1000):03d}"


def calc_signature(msg: str, nonce: str, token: str) -> str:
    """
    OneNET/DMP 签名算法：
        signature = Base64( MD5( token + nonce + msg ) )
    """
    raw = (token + nonce + msg).encode("utf-8")
    md5_bytes = hashlib.md5(raw).digest()
    return base64.b64encode(md5_bytes).decode("utf-8")


def verify_signature(msg: Optional[str], nonce: Optional[str], signature: Optional[str]) -> bool:
    if not DMP_TOKEN:
        return True
    if msg is None or nonce is None or signature is None:
        return False
    return calc_signature(msg, nonce, DMP_TOKEN) == signature


def hex_to_coordinate(hex_str: str) -> Tuple[int, int]:
    """
    4 位 hex -> (x,y) ∈ [0,127]×[0,127]
    x: [bits[13]] + bits[0:6]
    y: [bits[12]] + bits[6:12]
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


# ================== DB ==================

def db_connect():
    """
    ✅ 你之前报错的根源之一：这里 password 必须是 DB_PASSWORD
    """
    if not DB_PASSWORD:
        raise RuntimeError("DB_PASSWORD is empty. Please set DB_PASSWORD in code or env.")

    return psycopg.connect(
        host=DB_HOST,
        port=DB_PORT,
        dbname=DB_NAME,
        user=DB_USER,
        password=DB_PASSWORD,  # ✅ 关键
        autocommit=True,
        row_factory=dict_row,
    )


CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS tilt_batches (
  id BIGSERIAL PRIMARY KEY,
  device_code TEXT NOT NULL,
  at_ms BIGINT NOT NULL,
  n_points INTEGER NOT NULL,
  coords JSONB NOT NULL,
  total_ms INTEGER,
  interval_ms INTEGER,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_tilt_batches_device_at
  ON tilt_batches (device_code, at_ms);
"""


def ensure_schema():
    with db_connect() as conn:
        with conn.cursor() as cur:
            cur.execute(CREATE_TABLE_SQL)


def insert_batch(
    device_code: str,
    at_ms: int,
    coords: List[Dict[str, Any]],
    total_ms: Optional[int],
    interval_ms: Optional[int],
) -> int:
    sql = """
    INSERT INTO tilt_batches(device_code, at_ms, n_points, coords, total_ms, interval_ms)
    VALUES (%s, %s, %s, %s, %s, %s)
    RETURNING id;
    """
    with db_connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                sql,
                (
                    device_code,
                    at_ms,
                    len(coords),
                    Jsonb(coords),
                    total_ms,
                    interval_ms,
                ),
            )
            row = cur.fetchone()
            return int(row["id"]) if row else -1


def find_latest_device_code() -> Optional[str]:
    sql = "SELECT device_code FROM tilt_batches ORDER BY at_ms DESC LIMIT 1;"
    with db_connect() as conn:
        with conn.cursor() as cur:
            cur.execute(sql)
            row = cur.fetchone()
    return str(row["device_code"]) if row else None


def fetch_latest_batches(n: int, device_code: Optional[str] = None) -> List[Dict[str, Any]]:
    n = max(1, min(int(n), 200))
    wh = ""
    params: List[Any] = []
    if device_code:
        wh = "WHERE device_code = %s"
        params.append(device_code)

    sql = f"""
    SELECT id, device_code, at_ms, n_points, interval_ms, total_ms, created_at
    FROM tilt_batches
    {wh}
    ORDER BY at_ms DESC
    LIMIT %s;
    """
    params.append(n)

    with db_connect() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()

    for r in rows:
        r["at_time"] = ms_to_str(int(r["at_ms"]))
        try:
            r["created_at_time"] = r["created_at"].astimezone(TZINFO).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            r["created_at_time"] = str(r.get("created_at", ""))
    return rows


def fetch_batch_detail(batch_id: int) -> Optional[Dict[str, Any]]:
    sql = """
    SELECT id, device_code, at_ms, n_points, coords, interval_ms, total_ms, created_at
    FROM tilt_batches
    WHERE id = %s;
    """
    with db_connect() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (batch_id,))
            row = cur.fetchone()

    if not row:
        return None

    row["at_time"] = ms_to_str(int(row["at_ms"]))
    try:
        row["created_at_time"] = row["created_at"].astimezone(TZINFO).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        row["created_at_time"] = str(row.get("created_at", ""))

    coords = row.get("coords") or []
    coords2 = []
    for p in coords:
        try:
            t_ms = int(p.get("t_ms", 0))
            coords2.append(
                {
                    "x": int(p.get("x", 0)),
                    "y": int(p.get("y", 0)),
                    "t_ms": t_ms,
                    "t_time": ms_to_str(t_ms) if t_ms else "",
                }
            )
        except Exception:
            continue

    row["coords"] = coords2
    return row


def fetch_batches_query(
    start_ms: Optional[int],
    end_ms: Optional[int],
    device_code: Optional[str],
    page: int,
    page_size: int,
) -> Dict[str, Any]:
    page = max(1, int(page))
    page_size = max(1, min(int(page_size), 200))
    offset = (page - 1) * page_size

    wh: List[str] = []
    params: List[Any] = []

    if device_code:
        wh.append("device_code = %s")
        params.append(device_code)
    if start_ms is not None:
        wh.append("at_ms >= %s")
        params.append(int(start_ms))
    if end_ms is not None:
        wh.append("at_ms <= %s")
        params.append(int(end_ms))

    where_sql = ("WHERE " + " AND ".join(wh)) if wh else ""

    count_sql = f"SELECT COUNT(*) AS c FROM tilt_batches {where_sql};"
    list_sql = f"""
    SELECT id, device_code, at_ms, n_points, interval_ms, total_ms, created_at
    FROM tilt_batches
    {where_sql}
    ORDER BY at_ms DESC
    LIMIT %s OFFSET %s;
    """

    with db_connect() as conn:
        with conn.cursor() as cur:
            cur.execute(count_sql, params)
            total = int(cur.fetchone()["c"])

            cur.execute(list_sql, params + [page_size, offset])
            rows = cur.fetchall()

    for r in rows:
        r["at_time"] = ms_to_str(int(r["at_ms"]))
        try:
            r["created_at_time"] = r["created_at"].astimezone(TZINFO).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            r["created_at_time"] = str(r.get("created_at", ""))

    return {
        "ok": True,
        "page": page,
        "page_size": page_size,
        "total": total,
        "items": rows,
    }


# ================== 解析 value_hex -> 一批点（带 t_ms） ==================

@dataclass
class ParsedBatch:
    device_code: str
    at_ms: int
    coords: List[Dict[str, int]]  # each: {x,y,t_ms}
    total_ms: int
    interval_ms: int


_prev_at_by_device: Dict[str, int] = {}


def decode_value_hex(value_hex: str) -> Dict[str, Any]:
    raw_bytes = bytes.fromhex(value_hex)
    decoded_str = raw_bytes.decode("utf-8")
    return json.loads(decoded_str)

def parse_batch_from_value(value_hex: str, at_ms: Optional[int]) -> ParsedBatch:
    """
    value_hex 内部是 JSON（hex 编码）：
      {"dev":"WALLPLUMB_003","t":"...","v":["ABCD",...],"c":20}

    生成：
      - device_code
      - coords: 为每个点生成 t_ms（均匀铺开）
      - total_ms, interval_ms
    """
    inner = decode_value_hex(value_hex)
    dev = str(inner.get("dev") or inner.get("device") or inner.get("device_code") or "UNKNOWN")
    v_list = inner.get("v", [])
    if not isinstance(v_list, list):
        raise ValueError("inner JSON missing v list")

    coords_xy: List[Dict[str, int]] = []
    for h in v_list[:MAX_POINTS]:
        hs = str(h).strip().upper()
        if len(hs) != 4:
            continue
        x, y = hex_to_coordinate(hs)
        coords_xy.append({"x": x, "y": y})

    if not coords_xy:
        raise ValueError("no valid points in batch")

    n = len(coords_xy)
    if at_ms is None:
        at_ms = now_ms()

    prev_at = _prev_at_by_device.get(dev)

    total_ms = DEFAULT_TOTAL_MS
    if isinstance(prev_at, int) and at_ms > prev_at:
        total_ms = at_ms - prev_at

    # 这一批起始时刻：优先 prev_at
    start_ms = prev_at if isinstance(prev_at, int) else (at_ms - total_ms)

    _prev_at_by_device[dev] = int(at_ms)

    interval_ms = int(total_ms / n) if n > 0 else DEFAULT_INTERVAL_MS
    interval_ms = max(50, int(interval_ms))

    dt = float(total_ms) / float(n) if n > 0 else float(total_ms)

    coords: List[Dict[str, int]] = []
    for idx, c in enumerate(coords_xy):
        t_ms = int(start_ms + (idx + 1) * dt)
        coords.append({"x": c["x"], "y": c["y"], "t_ms": t_ms})

    return ParsedBatch(
        device_code=dev,
        at_ms=int(at_ms),
        coords=coords,
        total_ms=int(total_ms),
        interval_ms=int(interval_ms),
    )


# ================== ✅ Animator：实现逐点动画 & 可清空 ==================

class RealtimePointAnimator:
    """
    多批点也不丢：pending_queue 采用队列（deque），不断追加。
    /coords_data 每次 step 只放出 1 个点 -> visible & history 都逐点增长。
    """
    def pop_chunk(self, chunk: int = 20) -> Tuple[List[Dict[str, int]], int]:
        """
        ✅ 一次弹出 chunk 个“新点”（来自 pending_queue）
        返回：new_points, interval_ms
        new_points: [{x,y,t_ms}, ...]
        """
        chunk = max(1, int(chunk))

        with self.lock:
            n = min(chunk, len(self.pending_queue))
            out = [self.pending_queue.popleft() for _ in range(n)]
            interval = int(self.interval_ms)

        # 统一字段 & 类型（防止 out 里混进别的键）
        new_points = []
        for p in out:
            try:
                new_points.append(
                    {
                        "x": int(p["x"]),
                        "y": int(p["y"]),
                        "t_ms": int(p.get("t_ms") or now_ms()),
                    }
                )
            except Exception:
                continue

        return new_points, interval

    def __init__(self, max_points: int, max_history: int):
        self.max_points = max_points
        self.max_history = max_history

        self.visible_points: Deque[Dict[str, int]] = deque()
        self.history_points: Deque[Dict[str, int]] = deque()

        self.pending_queue: Deque[Dict[str, int]] = deque()
        self.interval_ms: int = DEFAULT_INTERVAL_MS

        self.lock = threading.Lock()

        # ✅ 清空后禁止“从 DB 回补”造成又出现
        self.cleared_at_ms: Optional[int] = None

    def clear(self):
        with self.lock:
            self.visible_points.clear()
            self.history_points.clear()
            self.pending_queue.clear()
            self.cleared_at_ms = now_ms()

    def push_batch(self, coords: List[Dict[str, int]], interval_ms: Optional[int]):
        if not coords:
            return
        with self.lock:
            # 清空后：允许新点进入（清空只是把旧点扔掉）
            # pending 追加
            for p in coords:
                try:
                    self.pending_queue.append(
                        {"x": int(p["x"]), "y": int(p["y"]), "t_ms": int(p.get("t_ms") or now_ms())}
                    )
                except Exception:
                    continue

            # pending 太大时做个保护（避免无限涨）
            while len(self.pending_queue) > self.max_history:
                self.pending_queue.popleft()

            if interval_ms is not None:
                try:
                    self.interval_ms = max(50, int(interval_ms))
                except Exception:
                    pass

    def _colorize(self, pts_list: List[Dict[str, int]]) -> List[Dict[str, Any]]:
        n = len(pts_list)
        if n == 0:
            return []
        q1, q2, q3 = n // 4, n // 2, (3 * n) // 4
        out = []
        for i, p in enumerate(pts_list):
            if i < q1:
                color, size = "#000000", 4
            elif i < q2:
                color, size = "#888888", 4
            elif i < q3:
                color, size = "#0000FF", 4
            else:
                color, size = "#FF0000", 5
            out.append({"x": p["x"], "y": p["y"], "color": color, "size": size})
        return out

    def step(self) -> Tuple[List[Dict[str, Any]], List[Dict[str, int]], int]:
        """
        每次调用只放出 1 个点（如果 pending 有）
        返回：colored_points（右侧）、history（左侧）、interval_ms
        """
        with self.lock:
            if self.pending_queue:
                p = self.pending_queue.popleft()

                # visible
                self.visible_points.append({"x": p["x"], "y": p["y"]})
                while len(self.visible_points) > self.max_points:
                    self.visible_points.popleft()

                # history
                self.history_points.append({"t_ms": p["t_ms"], "x": p["x"], "y": p["y"]})
                while len(self.history_points) > self.max_history:
                    self.history_points.popleft()

            visible_list = list(self.visible_points)
            history_list = list(self.history_points)
            interval = int(self.interval_ms)

        return self._colorize(visible_list), history_list, interval


_ANIMATORS: Dict[str, RealtimePointAnimator] = {}


def get_animator(device_code: str) -> RealtimePointAnimator:
    if device_code not in _ANIMATORS:
        _ANIMATORS[device_code] = RealtimePointAnimator(MAX_POINTS, MAX_HISTORY)
    return _ANIMATORS[device_code]


# ================== FastAPI ==================

class CallbackBody(BaseModel):
    msg: str
    signature: Optional[str] = None
    nonce: Optional[str] = None
    time: Optional[int] = None
    id: Optional[str] = None


class SimPushBody(BaseModel):
    value: str
    at: Optional[int] = None


class ClearBody(BaseModel):
    device_code: Optional[str] = None


app = FastAPI(
    title="Wall Tilt Monitor Backend",
    description="墙体倾斜监测后端服务（FastAPI + PostgreSQL）",
    version="5.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("startup")
def _startup():
    ensure_schema()
    logger.info("DB schema ensured.")


@app.get("/ping")
def ping():
    return {"ok": True}


@app.get("/db_ping")
def db_ping():
    try:
        with db_connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 AS one;")
                row = cur.fetchone()
        return {
            "ok": True,
            "select": int(row["one"]) if row else None,
            "db": {"host": DB_HOST, "port": DB_PORT, "name": DB_NAME, "user": DB_USER},
        }
    except Exception as e:
        logger.exception("db_ping failed")
        return JSONResponse(
            status_code=200,
            content={
                "ok": False,
                "error": str(e),
                "db": {"host": DB_HOST, "port": DB_PORT, "name": DB_NAME, "user": DB_USER},
            },
        )


# ================== ✅ 实时动画接口 ==================

@app.post("/coords_clear")
def coords_clear(body: ClearBody):
    """
    ✅ 清空实时点图（左右都清空），但不影响数据库
    """
    dev = (body.device_code or "").strip()
    if not dev:
        dev = find_latest_device_code() or ""
    if not dev:
        return {"ok": True, "cleared": True, "device_code": "", "ts_ms": now_ms()}

    animator = get_animator(dev)
    animator.clear()
    return {"ok": True, "cleared": True, "device_code": dev, "ts_ms": now_ms()}


@app.get("/coords_clear")
def coords_clear_get(device_code: Optional[str] = Query(default=None)):
    """
    ✅ 兼容 GET 清空（方便你前端直接 fetch）
    """
    dev = (device_code or "").strip()
    if not dev:
        dev = find_latest_device_code() or ""
    if not dev:
        return {"ok": True, "cleared": True, "device_code": "", "ts_ms": now_ms()}

    animator = get_animator(dev)
    animator.clear()
    return {"ok": True, "cleared": True, "device_code": dev, "ts_ms": now_ms()}


@app.get("/coords_data")
def coords_data(
    device_code: Optional[str] = Query(default=None),
    chunk: int = Query(default=20, ge=1, le=500),
):
    """
    ✅ chunk 版：一次返回一批 new_points（用于前端缓存+逐点播放）
      - new_points：本次新弹出的点（最多 chunk 个）
      - interval_ms：建议前端“目标节拍”的参考
      - server_ts_ms：后端生成本次响应的时刻（前端算传输延迟用）
    """
    try:
        dev = (device_code or "").strip()
        if not dev:
            dev = find_latest_device_code() or ""

        if not dev:
            return {
                "ok": True,
                "new_points": [],
                "interval_ms": DEFAULT_INTERVAL_MS,
                "tz": TZ_NAME,
                "device_code": "",
                "server_ts_ms": now_ms(),
            }

        animator = get_animator(dev)
        new_points, interval_ms = animator.pop_chunk(chunk)

        return {
            "ok": True,
            "new_points": new_points,
            "interval_ms": int(interval_ms),
            "tz": TZ_NAME,
            "device_code": dev,
            "server_ts_ms": now_ms(),
        }
    except Exception as e:
        logger.exception("coords_data failed")
        return JSONResponse(
            status_code=200,
            content={"ok": False, "new_points": [], "interval_ms": 1000, "error": str(e)},
        )


# ================== callback（OneNET/DMP） ==================

@app.get("/callback", response_class=PlainTextResponse)
def callback_verify(
    msg: Optional[str] = Query(default=None),
    nonce: Optional[str] = Query(default=None),
    signature: Optional[str] = Query(default=None),
) -> str:
    if verify_signature(msg, nonce, signature):
        return msg or ""
    raise HTTPException(status_code=403, detail="signature error")
@app.post("/callback")
def callback_push(body: CallbackBody):
    """
    OneNET/DMP 推送入口：
      body.msg 是业务 JSON 字符串，内部一般包含：
        {"value":"<hex>","at":<ms>, ...}
    """
    if not verify_signature(body.msg, body.nonce, body.signature):
        return {"received": False, "error": "bad signature"}

    try:
        biz_data = json.loads(body.msg)
    except Exception:
        logger.exception("bad msg json")
        return {"received": False, "error": "bad msg json"}

    value_hex = biz_data.get("value")
    at_ms = biz_data.get("at")

    if isinstance(at_ms, str):
        try:
            at_ms = int(at_ms)
        except Exception:
            at_ms = None

    if not isinstance(value_hex, str) or not value_hex:
        return {"received": False, "error": "no value"}

    try:
        batch = parse_batch_from_value(value_hex, at_ms)

        # 1) 写 DB（历史查询用）
        new_id = insert_batch(
            device_code=batch.device_code,
            at_ms=batch.at_ms,
            coords=batch.coords,
            total_ms=batch.total_ms,
            interval_ms=batch.interval_ms,
        )

        # 2) ✅ 喂给 Animator（实时逐点动画用）
        get_animator(batch.device_code).push_batch(batch.coords, batch.interval_ms)

        return {"received": True, "id": new_id, "device_code": batch.device_code}
    except Exception as e:
        logger.exception("callback_push error")
        return {"received": False, "error": str(e)}


@app.post("/sim_push")
def sim_push(body: SimPushBody):
    """
    本地模拟推送（不验签），同样写 DB + 喂给 Animator
    body.value: 必须是 hex（里面是 JSON，含 dev/v）
    """
    if not body.value:
        return {"received": False, "error": "empty value"}

    try:
        batch = parse_batch_from_value(body.value, body.at)

        new_id = insert_batch(
            device_code=batch.device_code,
            at_ms=batch.at_ms,
            coords=batch.coords,
            total_ms=batch.total_ms,
            interval_ms=batch.interval_ms,
        )

        get_animator(batch.device_code).push_batch(batch.coords, batch.interval_ms)

        return {"received": True, "id": new_id, "device_code": batch.device_code}
    except Exception as e:
        logger.exception("sim_push error")
        return JSONResponse(status_code=500, content={"received": False, "error": str(e)})


# ================== batches viewer APIs ==================

@app.get("/batches/latest")
def batches_latest(
    n: int = Query(default=10, ge=1, le=200),
    device_code: Optional[str] = Query(default=None),
):
    try:
        items = fetch_latest_batches(n=n, device_code=device_code)
        return {"ok": True, "n": n, "items": items}
    except Exception as e:
        logger.exception("batches_latest failed")
        return JSONResponse(status_code=200, content={"ok": False, "error": str(e), "items": []})


@app.get("/batches/query")
def batches_query(
    start_ms: Optional[int] = Query(default=None),
    end_ms: Optional[int] = Query(default=None),
    device_code: Optional[str] = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=200),
):
    try:
        return fetch_batches_query(start_ms, end_ms, device_code, page, page_size)
    except Exception as e:
        logger.exception("batches_query failed")
        return JSONResponse(status_code=200, content={"ok": False, "error": str(e), "items": [], "total": 0})


@app.get("/batches/list")
def batches_list(
    start_ms: Optional[int] = Query(default=None),
    end_ms: Optional[int] = Query(default=None),
    device_code: Optional[str] = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=200),
):
    return batches_query(start_ms, end_ms, device_code, page, page_size)


@app.get("/batches/search")
def batches_search(
    start_ms: Optional[int] = Query(default=None),
    end_ms: Optional[int] = Query(default=None),
    device_code: Optional[str] = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=200),
):
    return batches_query(start_ms, end_ms, device_code, page, page_size)


@app.get("/batches/{batch_id}")
def batches_detail(batch_id: int):
    try:
        item = fetch_batch_detail(batch_id)
        if not item:
            return JSONResponse(status_code=404, content={"ok": False, "error": "not found"})
        return {"ok": True, "item": item, "tz": TZ_NAME}
    except Exception as e:
        logger.exception("batches_detail failed")
        return JSONResponse(status_code=200, content={"ok": False, "error": str(e)})


# ================== main ==================

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host="0.0.0.0",
        port=10014,
        reload=True,
        access_log=False,
    )
