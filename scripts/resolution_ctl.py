#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""容器服务分辨率控制端点 (在宿主机运行, 无第三方依赖).

POST /resolution  {"size":"1024x1280"}  -> 切换分辨率 (改 .env + 重启 wechat + cua-spacesd)
GET  /resolution                        -> {"ok":true,"size":...,"allowed":[...]}
鉴权: Authorization: Bearer $CUA_ENV_TOKEN  (同 VLM 桥).

返回 200 后微信已重启; 若出现"登录确认窗", agent 需点一次"登录"恢复 (登录态数据卷保留).
"""
import json
import os
import subprocess

from http.server import BaseHTTPRequestHandler, HTTPServer

DIR = "/home/agentdesk/wechat-use-kiri"
SCRIPT = os.path.join(DIR, "set_resolution.sh")
ENV = os.path.join(DIR, ".env")
PORT = int(os.environ.get("RESOLUTION_PORT", 3214))
# 白名单: 已实测验证过的分辨率
ALLOWED = ("1024x768", "1280x1024", "1024x1280", "900x1280")


def _load_token():
    try:
        for line in open(ENV, encoding="utf-8"):
            if line.startswith("CUA_ENV_TOKEN="):
                return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return ""


def current_size():
    try:
        for line in open(ENV, encoding="utf-8"):
            if line.startswith("CUA_VLM_SIZE="):
                return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return "1024x768"


def switch(res):
    p = subprocess.run(["bash", SCRIPT, "-y", res], capture_output=True,
                       text=True, timeout=240, cwd=DIR)
    return p.returncode, (p.stdout + p.stderr)[-600:]


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, obj):
        b = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _auth(self):
        tok = (self.headers.get("Authorization") or "").replace("Bearer ", "").strip()
        return bool(TOKEN) and tok == TOKEN

    def do_GET(self):
        if self.path != "/resolution":
            return self._send(404, {"ok": False, "err": "not found"})
        if not self._auth():
            return self._send(401, {"ok": False, "err": "unauthorized"})
        self._send(200, {"ok": True, "size": current_size(), "allowed": list(ALLOWED)})

    def do_POST(self):
        if self.path != "/resolution":
            return self._send(404, {"ok": False, "err": "not found"})
        if not self._auth():
            return self._send(401, {"ok": False, "err": "unauthorized"})
        n = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
        except Exception:
            return self._send(400, {"ok": False, "err": "bad json"})
        res = str(body.get("size") or "").strip()
        if res not in ALLOWED:
            return self._send(422, {"ok": False, "err": "size not allowed",
                                    "allowed": list(ALLOWED)})
        try:
            rc, out = switch(res)
        except subprocess.TimeoutExpired:
            return self._send(500, {"ok": False, "err": "switch timeout"})
        if rc == 0:
            self._send(200, {"ok": True, "size": res,
                             "note": "微信已重启; 若出现登录确认窗需点一次'登录'恢复"})
        else:
            self._send(500, {"ok": False, "err": "switch failed", "out": out})

    def log_message(self, *a):
        pass


TOKEN = _load_token()
if __name__ == "__main__":
    HTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
