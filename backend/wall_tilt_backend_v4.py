#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
墙体倾斜监测后端（FastAPI + PostgreSQL）

提供：
- GET  /ping
- GET  /db_ping
- GET  /coords_data                     # 给实时前端（最近 20 点 + history）
- GET  /callback                        # OneNET/DMP URL 验证
- POST /callback                        # OneNET/DMP 推送入口（写 DB）
- POST /sim_push                        # 本地模拟推送（写 DB）

批数据查看（给“数据查看弹窗”）：
- GET  /batches/latest?n=10&device_code=xxx
- GET  /batches/query?start_ms=...&end_ms=...&device_code=...&page=1&page_size=20
- GET  /batches/list   (query 的别名，兼容旧前端)
- GET  /batches/search (query 的别名，兼容旧前端)
- GET  /batches/{id}

注意：
- 现在支持“把 DB 配置写进代码里”（DB_CFG），也支持环境变量覆盖：
    DB_HOST, DB_PORT, DB_NAME, DB_USER, DB_PASSWORD
- 时区可用 APP_TZ 指定（如 Asia/Shanghai 或 Europe/Zurich）
"""

import base64
import hashlib
import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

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
DMP_TOKEN: str = os.getenv("DMP_TOKEN", "######").strip()

# ✅✅✅ DB 配置（写在代码里）
# 你只需要改这里的 password（别把真实密码提交到 Git）
DB_CFG = {
    "host": "127.0.0.1",
    "port": 5432,
    "name": "wall_tilt",
    "user": "displacement_monitoring",
    "password": "######",  # <<< 改这里
}

# ✅ 仍允许环境变量覆盖（可选）
DB_HOST = os.getenv("DB_HOST", DB_CFG["host"])
DB_PORT = int(os.getenv("DB_PORT", str(DB_CFG["port"])))
DB_NAME = os.getenv("DB_NAME", DB_CFG["name"])
DB_USER = os.getenv("DB_USER", DB_CFG["user"])
DB_PASSWORD = os.getenv("DB_PASSWORD", DB_CFG["password"])

# 前端 CORS
ALLOWED_ORIGINS: List[str] = [
    "http://172.16.20.127:5173",
    "http://localhost:5173",
]

# 动画/历史窗口参数（/coords_data）
MAX_POINTS: int = 20
MAX_HISTORY: int = 5000
DEFAULT_INTERVAL_MS: int = 200
DEFAULT_TOTAL_MS: int = 2000
HISTORY_BATCH_LIMIT: int = 400  # 每次 /coords_data 最多回溯多少批（越大越重）

# 时区
APP_TZ = os.getenv("APP_TZ", "").strip()  # 例如 Asia/Shanghai 或 Europe/Zurich
SYSTEM_TZ = os.getenv("TZ", "").strip()
TZ_NAME = APP_TZ or SYSTEM_TZ or "UTC"


# ================== 日志 ==================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
)
logger = logging.getLogger("wall_tilt_backend")

uvicorn_access_logger = logging.getLogger("uvicorn.access")
uvicorn_access_logger.disabled = True

logger.info("==== 后端启动：DMP_TOKEN %s ====", "已配置" if DMP_TOKEN else "为空（跳过验签）")
logger.info(
    "==== DB: host=%s port=%s name=%s user=%s password=%s ====",
    DB_HOST,
    DB_PORT,
    DB_NAME,
    DB_USER,
    "***" if DB_PASSWORD else "(empty)",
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


def ms_to_dt(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).astimezone(TZINFO)


def ms_to_str(ms: int) -> str:
    dt = ms_to_dt(ms)
    return dt.strftime("%Y-%m-%d %H:%M:%S.") + f"{int(dt.microsecond/1000):03d}"


def now_ms() -> int:
    return int(datetime.now(tz=timezone.utc).timestamp() * 1000)


def calc_signature(msg: str, nonce: str, token: str) -> str:
    raw = (token + nonce + msg).encode("utf-8")
    md5_bytes = hashlib.md5(raw).digest()
    return base64.b64encode(md5_bytes).decode("utf-8")


def verify_signature(
    msg: Optional[str],
    nonce: Optional[str],
    signature: Optional[str],
) -> bool:
    if not DMP_TOKEN:
        return True
    if msg is None or nonce is None or signature is None:
        return False
    return calc_signature(msg, nonce, DMP_TOKEN) == signature


def hex_to_coordinate(hex_str: str) -> Tuple[int, int]:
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
    # ✅ 这里给更直观的报错（避免你再看不懂）
    if not DB_PASSWORD or DB_PASSWORD == "REPLACE_WITH_REAL_PASSWORD":
        raise RuntimeError(
            "数据库密码未配置：请在代码里把 DB_CFG['password'] 改成真实密码，"
            "或通过环境变量 DB_PASSWORD 提供。"
        )

    return psycopg.connect(
        host=DB_HOST,
        port=DB_PORT,
        dbname=DB_NAME,
        user=DB_USER,
        password=DB_PASSWORD,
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


def fetch_latest_batches(n: int, device_code: Optional[str] = None) -> List[Dict[str, Any]]:
    n = max(1, min(int(n), 200))
    cond = ""
    params: List[Any] = []
    if device_code:
        cond = "WHERE device_code = %s"
        params.append(device_code)

    sql = f"""
    SELECT id, device_code, at_ms, n_points, interval_ms, total_ms, created_at
    FROM tilt_batches
    {cond}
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
        r["created_at_time"] = r["created_at"].astimezone(TZINFO).strftime("%Y-%m-%d %H:%M:%S")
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
    row["created_at_time"] = row["created_at"].astimezone(TZINFO).strftime("%Y-%m-%d %H:%M:%S")

    coords = row.get("coords") or []
    coords2 = []
    for p in coords:
        t_ms = int(p.get("t_ms", 0))
        coords2.append(
            {
                "x": int(p.get("x", 0)),
                "y": int(p.get("y", 0)),
                "t_ms": t_ms,
                "t_time": ms_to_str(t_ms) if t_ms else "",
            }
        )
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
        r["created_at_time"] = r["created_at"].astimezone(TZINFO).strftime("%Y-%m-%d %H:%M:%S")

    return {
        "ok": True,
        "page": page,
        "page_size": page_size,
        "total": total,
        "items": rows,
    }


def find_latest_device_code() -> Optional[str]:
    sql = "SELECT device_code FROM tilt_batches ORDER BY at_ms DESC LIMIT 1;"
    with db_connect() as conn:
        with conn.cursor() as cur:
            cur.execute(sql)
            row = cur.fetchone()
    return str(row["device_code"]) if row else None


def load_recent_points_for_coords_data(device_code: Optional[str]) -> Dict[str, Any]:
    if not device_code:
        device_code = find_latest_device_code()

    if not device_code:
        return {
            "points": [],
            "interval_ms": DEFAULT_INTERVAL_MS,
            "history": [],
            "latest_t_ms": None,
            "latest_time": "",
            "tz": TZ_NAME,
            "device_code": "",
        }

    sql = """
    SELECT coords, interval_ms, total_ms, at_ms
    FROM tilt_batches
    WHERE device_code = %s
    ORDER BY at_ms DESC
    LIMIT %s;
    """
    with db_connect() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (device_code, HISTORY_BATCH_LIMIT))
            rows = cur.fetchall()

    all_pts: List[Dict[str, int]] = []
    latest_interval = DEFAULT_INTERVAL_MS
    latest_at = None

    for idx, r in enumerate(rows):
        if idx == 0:
            latest_interval = int(r.get("interval_ms") or DEFAULT_INTERVAL_MS)
            latest_at = int(r.get("at_ms") or 0)
        coords = r.get("coords") or []
        for p in coords:
            try:
                all_pts.append(
                    {
                        "t_ms": int(p.get("t_ms")),
                        "x": int(p.get("x")),
                        "y": int(p.get("y")),
                    }
                )
            except Exception:
                continue

    if not all_pts:
        return {
            "points": [],
            "interval_ms": latest_interval,
            "history": [],
            "latest_t_ms": None,
            "latest_time": "",
            "tz": TZ_NAME,
            "device_code": device_code,
        }

    all_pts.sort(key=lambda x: x["t_ms"])
    if len(all_pts) > MAX_HISTORY:
        all_pts = all_pts[-MAX_HISTORY:]

    visible = all_pts[-MAX_POINTS:]
    n = len(visible)

    q1 = n // 4
    q2 = n // 2
    q3 = (3 * n) // 4

    points_colored: List[Dict[str, Any]] = []
    for i, p in enumerate(visible):
        if i < q1:
            color, size = "#000000", 4
        elif i < q2:
            color, size = "#888888", 4
        elif i < q3:
            color, size = "#0000FF", 4
        else:
            color, size = "#FF0000", 5
        points_colored.append({"x": p["x"], "y": p["y"], "color": color, "size": size})

    latest_t_ms = int(all_pts[-1]["t_ms"])
    return {
        "points": points_colored,
        "interval_ms": max(50, latest_interval),
        "history": all_pts,
        "latest_t_ms": latest_t_ms,
        "latest_time": ms_to_str(latest_t_ms),
        "tz": TZ_NAME,
        "device_code": device_code,
        "latest_at_ms": latest_at,
        "latest_at_time": ms_to_str(int(latest_at)) if latest_at else "",
    }


# ================== 解析 value_hex -> 批数据 ==================

@dataclass
class ParsedBatch:
    device_code: str
    at_ms: int
    coords: List[Dict[str, int]]  # each: {x,y,t_ms}
    total_ms: int
    interval_ms: int


_prev_at_ms: Optional[int] = None


def decode_value_hex(value_hex: str) -> Dict[str, Any]:
    raw_bytes = bytes.fromhex(value_hex)
    decoded_str = raw_bytes.decode("utf-8")
    return json.loads(decoded_str)


def parse_batch_from_value(value_hex: str, at_ms: Optional[int]) -> ParsedBatch:
    global _prev_at_ms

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

    total_ms = DEFAULT_TOTAL_MS
    if isinstance(_prev_at_ms, int) and at_ms > _prev_at_ms:
        total_ms = at_ms - _prev_at_ms
    start_ms = (at_ms - total_ms) if not isinstance(_prev_at_ms, int) else _prev_at_ms

    _prev_at_ms = at_ms

    interval_ms = int(total_ms / n) if n > 0 else DEFAULT_INTERVAL_MS
    interval_ms = max(50, interval_ms)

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


app = FastAPI(
    title="Wall Tilt Monitor Backend",
    description="墙体倾斜监测后端服务（FastAPI + PostgreSQL）",
    version="4.0.1",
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


@app.get("/coords_data")
def coords_data(device_code: Optional[str] = Query(default=None)):
    try:
        data = load_recent_points_for_coords_data(device_code)
        return data
    except Exception as e:
        logger.exception("coords_data failed")
        return JSONResponse(
            status_code=200,
            content={"points": [], "interval_ms": 1000, "history": [], "ok": False, "error": str(e)},
        )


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
        new_id = insert_batch(
            device_code=batch.device_code,
            at_ms=batch.at_ms,
            coords=batch.coords,
            total_ms=batch.total_ms,
            interval_ms=batch.interval_ms,
        )
        return {"received": True, "id": new_id, "device_code": batch.device_code}
    except Exception as e:
        logger.exception("update_batch error")
        return {"received": False, "error": str(e)}


@app.post("/sim_push")
def sim_push(body: SimPushBody):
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
        return {"received": True, "id": new_id, "device_code": batch.device_code}
    except Exception as e:
        logger.exception("sim_push error")
        return JSONResponse(status_code=500, content={"received": False, "error": str(e)})


# ------------------ batches viewer APIs ------------------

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
