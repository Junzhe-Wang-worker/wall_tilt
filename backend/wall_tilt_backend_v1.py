from http.server import HTTPServer, BaseHTTPRequestHandler
import json
from urllib.parse import urlparse, parse_qs
import hashlib
import base64

HOST = "172.16.20.127"   # 或 "0.0.0.0"
PORT = 10014

# ========= 这里填平台配置的 Token =========
TOKEN = "######"
# =======================================


def calc_signature(msg: str, nonce: str, token: str) -> str:
    """
    按平台文档的方式计算签名：
    一般是 MD5(token + nonce + msg) 再 Base64。
    具体以你文档为准。
    """
    data = (token + nonce + msg).encode("utf-8")
    md = hashlib.md5(data).digest()
    return base64.b64encode(md).decode("ascii")


class SimpleHandler(BaseHTTPRequestHandler):
    def _set_json_headers(self, status_code=200):
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.end_headers()

    def _set_text_headers(self, status_code=200):
        self.send_response(status_code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()

    # ---------- GET：包括 /ping、/test、自定义 /callback 验证 ----------
    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)

        # 1) /ping：本地测试用
        if path == "/ping":
            self._set_json_headers(200)
            resp = {"status": "ok"}
            self.wfile.write(json.dumps(resp).encode("utf-8"))
            return

        # 2) /test：你自己的 GET 调试用（刚才已经用过）
        if path == "/test":
            print("收到 GET /test 请求")
            print("原始路径：", self.path)
            print("解析出的查询参数：", query)
            print("-" * 60)

            self._set_json_headers(200)
            resp = {
                "received": True,
                "method": "GET",
                "path": path,
                "query": query,
            }
            self.wfile.write(json.dumps(resp).encode("utf-8"))
            return

        # 3) /callback：平台 URL 验证用（自动回复 msg）
        if path == "/callback":
            msg_list = query.get("msg")
            nonce_list = query.get("nonce")
            sig_list = query.get("signature")

            if not (msg_list and nonce_list and sig_list):
                # 参数不全，直接 400
                self._set_text_headers(400)
                self.wfile.write(b"missing params")
                return

            msg = msg_list[0]
            nonce = nonce_list[0]
            signature = sig_list[0]

            cal_sig = calc_signature(msg, nonce, TOKEN)

            if cal_sig != signature:
                print("URL 验证签名失败：", signature, "!=", cal_sig)
                self._set_text_headers(403)
                self.wfile.write(b"invalid signature")
                return

            print("URL 验证成功，msg =", msg)

            # 按平台文档：必须原样返回 msg，状态码 200
            self._set_text_headers(200)
            self.wfile.write(msg.encode("utf-8"))
            return

        # 4) 其它路径：404
        self._set_json_headers(404)
        resp = {"error": "not found", "path": path}
        self.wfile.write(json.dumps(resp).encode("utf-8"))

    # ---------- POST：平台数据推送 /callback（自动回复 OK） ----------
    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path

        # 平台正式推数据
        if path == "/callback":
            content_length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(content_length) if content_length > 0 else b""
            body_text = body.decode("utf-8", errors="ignore")

            print("收到 POST /callback，原始 body：", body_text)

            try:
                body_json = json.loads(body_text)
            except json.JSONDecodeError:
                print("POST /callback 不是合法 JSON")
                self._set_text_headers(400)
                self.wfile.write(b"invalid json")
                return

            msg = body_json.get("msg", "")
            nonce = body_json.get("nonce", "")
            signature = body_json.get("signature", "")
            msg_id = body_json.get("id", "")
            msg_time = body_json.get("time", None)

            # 1) 验证签名
            if not (msg and nonce and signature):
                self._set_text_headers(400)
                self.wfile.write(b"missing fields")
                return

            cal_sig = calc_signature(msg, nonce, TOKEN)
            if cal_sig != signature:
                print("数据推送签名失败：", signature, "!=", cal_sig)
                # 根据需求：可以返回 403 或者 200（但内部丢弃）
                self._set_text_headers(403)
                self.wfile.write(b"invalid signature")
                return

            print("数据推送验签通过，id =", msg_id, "time =", msg_time)

            # 2) msg 里面一般是业务 JSON 字符串，可以再解析一层
            try:
                biz_data = json.loads(msg)
            except Exception:
                biz_data = {"raw": msg}
            print("业务数据：", biz_data)
            print("-" * 60)

            # TODO：这里写你自己的业务逻辑，例如写文件、入库、通知别的服务等

            # 3) 自动回复平台：表示收到了，处理成功
            self._set_text_headers(200)
            self.wfile.write(b"ok")
            return

        # 其它路径的 POST：404
        self._set_json_headers(404)
        resp = {"error": "not found", "path": path}
        self.wfile.write(json.dumps(resp).encode("utf-8"))


def run_server():
    server = HTTPServer((HOST, PORT), SimpleHandler)
    print(f"简单 HTTP 服务器已启动，监听 {HOST}:{PORT}")
    print("GET  /ping        本地测试")
    print("GET  /test        本地 GET 调试")
    print("GET  /callback    平台 URL 验证（自动回 msg）")
    print("POST /callback    平台数据推送（自动回 ok）")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n收到 Ctrl+C，准备退出...")
    finally:
        server.server_close()
        print("服务器已关闭。")


if __name__ == "__main__":
    run_server()
