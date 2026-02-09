#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
模拟设备推送：POST /sim_push
- 自动生成 value_hex（hex 编码的 JSON）
- v 列表是 20 个点（可调），点在 0~127 的网格里“随机游走”
- 用 at_ms 保证后端能生成合理的 t_ms 序列

用法示例：
  python sim_push.py --url http://172.16.20.127:10014 --device WALLPLUMB_003 --period 0.2 --points 20
  python sim_push.py --url http://127.0.0.1:10014 --once
"""

import argparse
import json
import random
import time
from datetime import datetime, timezone
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError


def now_ms() -> int:
    return int(datetime.now(tz=timezone.utc).timestamp() * 1000)


def clamp(v: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, v))


def coordinate_to_hex(x: int, y: int) -> str:
    """
    把 (x,y) 反向编码成 4 位 hex，使得你后端 hex_to_coordinate() 解出来就是这个 (x,y)。

    后端解码逻辑：
      x_bits = [bits[13]] + bits[0:6]  -> x 的 7 个 bit
      y_bits = [bits[12]] + bits[6:12] -> y 的 7 个 bit
    所以我们把 x 的 bit0..6 分配回这些 bits。
    """
    x = clamp(int(x), 0, 127)
    y = clamp(int(y), 0, 127)

    bits = [0] * 16

    # x: bit0 放到 bits[13]；bit1..6 放到 bits[0..5]
    bits[13] = (x >> 0) & 1
    for k in range(1, 7):
        bits[k - 1] = (x >> k) & 1  # bits[0] <- x bit1, ... bits[5] <- x bit6

    # y: bit0 放到 bits[12]；bit1..6 放到 bits[6..11]
    bits[12] = (y >> 0) & 1
    for k in range(1, 7):
        bits[5 + k] = (y >> k) & 1  # bits[6] <- y bit1, ... bits[11] <- y bit6

    val = 0
    for i in range(16):
        val |= (bits[i] & 1) << i

    return f"{val:04X}"


def build_value_hex(device: str, n_points: int, base_x: int, base_y: int) -> str:
    """
    构造 inner JSON 并转成 hex（utf-8 bytes 的 .hex()）
    """
    # 给每个点一点抖动，让图更真实
    v = []
    for _ in range(n_points):
        dx = random.randint(-3, 3)
        dy = random.randint(-3, 3)
        x = clamp(base_x + dx, 0, 127)
        y = clamp(base_y + dy, 0, 127)
        v.append(coordinate_to_hex(x, y))

    inner = {
        "dev": device,
        "t": datetime.now(timezone.utc).isoformat(),
        "v": v,
        "c": len(v),
    }

    s = json.dumps(inner, ensure_ascii=False, separators=(",", ":"))
    return s.encode("utf-8").hex()


def post_json(url: str, payload: dict, timeout: float = 5.0) -> dict:
    data = json.dumps(payload).encode("utf-8")
    req = Request(
        url=url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urlopen(req, timeout=timeout) as resp:
        body = resp.read().decode("utf-8", errors="replace")
        try:
            return json.loads(body)
        except Exception:
            return {"raw": body}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:10014", help="后端地址，如 http://172.16.20.127:10014")
    ap.add_argument("--device", default="WALLPLUMB_003", help="设备代码 dev")
    ap.add_argument("--points", type=int, default=20, help="每批点数（<=20 更贴合你后端 MAX_POINTS）")
    ap.add_argument("--period", type=float, default=0.2, help="发送周期（秒）")
    ap.add_argument("--once", action="store_true", help="只发一次")
    args = ap.parse_args()

    sim_url = args.url.rstrip("/") + "/sim_push"
    n_points = clamp(args.points, 1, 20)

    # 初始位置
    x = random.randint(10, 117)
    y = random.randint(10, 117)

    print(f"[SIM] POST {sim_url}")
    print(f"[SIM] device={args.device} points={n_points} period={args.period}s once={args.once}")

    while True:
        # 随机游走：每批整体移动一点
        x = clamp(x + random.randint(-2, 2), 0, 127)
        y = clamp(y + random.randint(-2, 2), 0, 127)

        value_hex = build_value_hex(args.device, n_points, x, y)
        payload = {"value": value_hex, "at": now_ms()}

        try:
            resp = post_json(sim_url, payload)
            print("[SIM] resp:", resp)
        except HTTPError as e:
            print("[SIM] HTTPError:", e.code, e.reason)
        except URLError as e:
            print("[SIM] URLError:", e.reason)
        except Exception as e:
            print("[SIM] ERROR:", repr(e))

        if args.once:
            break
        time.sleep(max(0.02, args.period))


if __name__ == "__main__":
    main()
