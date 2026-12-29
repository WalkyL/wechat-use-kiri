#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""容器服务分辨率控制端点 (容器内运行, 仅标准库).

POST /resolution  {"size":"1024x1280"}  -> 切换分辨率
GET  /resolution                        -> {"ok":true,"size":...,"allowed":[...]}
鉴权: Authorization: Bearer $CUA_ENV_TOKEN  (同 VLM 桥).

实现: 改栈目录 .env (DISPLAY_WIDTH/HEIGHT + CUA_VLM_SIZE) 后, 通过宿主
/var/run/docker.sock 的 Docker Engine API 重建 (recreate) wechat / cua-spacesd,
使新 env 生效。不依赖 docker CLI / compose 插件, 任何 Docker 主机可用。
返回 200 后微信已重启; 若出现"登录确认窗", agent 需点一次"登录"恢复。
"""
import http.client
import json
import os
import socket
import time

from http.server import BaseHTTPRequestHandler, HTTPServer

DIR = os.environ.get("RESOLUTION_DIR", "/srv")
ENV = os.path.join(DIR, ".env")
SOCK = os.environ.get("DOCKER_SOCK", "/var/run/docker.sock")
PORT = int(os.environ.get("RESOLUTION_PORT", 3214))
ALLOWED = ("1024x768", "1280x1024", "1024x1280", "900x1280", "1280x1280", "960x1280", "980x1280")
WECHAT = os.environ.get("WECHAT_CONTAINER", "wechat-use-kiri-wechat-1")
SPACESD = os.environ.get("SPACESD_CONTAINER", "wechat-use-kiri-cua-spacesd-1")

# wechat recreate 后的新容器 Id (供兄弟容器 HostConfig PidMode/NetworkMode 替换)
RECREATE_WECHAT_ID = {"id": ""}


def _api(method, path, body=None, timeout=240):
    c = http.client.HTTPConnection("localhost", timeout=timeout)
    c.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    c.sock.connect(SOCK)
    payload = json.dumps(body).encode() if body is not None else None
    hdr = {"Content-Type": "application/json"} if payload else {}
    c.request(method, path, body=payload, headers=hdr)
    r = c.getresponse()
    data = r.read()
    c.close()
    return r.status, data


def _set_env(key, value):
    lines = []
    seen = False
    for line in open(ENV, encoding="utf-8"):
        if line.startswith(key + "="):
            lines.append("%s=%s\n" % (key, value))
            seen = True
        else:
            lines.append(line)
    if not seen:
        lines.append("%s=%s\n" % (key, value))
    with open(ENV, "w", encoding="utf-8") as f:
        f.writelines(lines)


def _clean_nw(cfg):
    """清洗 NetworkingConfig: 端点 ID 随原容器删除失效, create 时重新生成."""
    nw = cfg.get("NetworkSettings", {}).get("NetworkingConfig", {})
    for ep in nw.get("EndpointsConfig", {}).values():
        ep.pop("EndpointID", None)
        ep.pop("ID", None)
    return nw


def _recreate(name, env_map, wait_healthy=False, timeout=150):
    st, raw = _api("GET", "/containers/%s/json" % name)
    if st != 200:
        return False, "get %s: %d" % (name, st)
    cfg = json.loads(raw)
    env = cfg.get("Config", {}).get("Env", []) or []
    keys = {}
    for e in env:
        if "=" in e:
            keys[e.split("=", 1)[0]] = e
    for k, v in env_map.items():
        keys[k] = "%s=%s" % (k, v)
    # HostConfig 里 PidMode/NetworkMode 常写成 container:<wechat 容器 Id>;
    # wechat 被 recreate 后 Id 变化, 必须替换 —— 统一改用容器名 (稳定),
    # docker create 按名解析, 避免 "No such container: <旧 Id>"。
    hc = dict(cfg.get("HostConfig", {}))
    for k in ("PidMode", "NetworkMode", "IpcMode", "UsernsMode"):
        v = hc.get(k) or ""
        if v.startswith("container:"):
            hc[k] = "container:%s" % WECHAT
    body = {
        "Hostname": cfg.get("Config", {}).get("Hostname", ""),
        "Image": cfg.get("Config", {}).get("Image"),
        "Env": list(keys.values()),
        "ExposedPorts": cfg.get("Config", {}).get("ExposedPorts", {}),
        "Labels": cfg.get("Config", {}).get("Labels", {}),
        "Healthcheck": cfg.get("Config", {}).get("Healthcheck", {}),
        "HostConfig": hc,
        "NetworkingConfig": _clean_nw(cfg),
    }
    try:
        _api("POST", "/containers/%s/stop?t=10" % name, timeout=30)
    except Exception:
        pass
    _api("DELETE", "/containers/%s?force=1" % name, timeout=30)
    st, raw = _api("POST", "/containers/create?name=%s" % name, body)
    if st not in (201, 200):
        return False, "create %s: %d %s" % (name, st, raw[:200])
    new_id = json.loads(raw).get("Id")
    _api("POST", "/containers/%s/start" % new_id, timeout=60)
    RECREATE_WECHAT_ID["id"] = new_id
    if wait_healthy:
        t0 = time.time()
        while time.time() - t0 < timeout:
            st, raw = _api("GET", "/containers/%s/json" % name, timeout=15)
            state = json.loads(raw).get("State", {})
            if state.get("Health", {}).get("Status") == "healthy":
                return new_id, ""
            if state.get("Status") == "exited":
                return False, "%s exited" % name
            time.sleep(3)
        return False, "%s not healthy in %ds" % (name, timeout)
    return new_id, ""


def switch(res):
    w, h = res.split("x")
    _set_env("DISPLAY_WIDTH", w)
    _set_env("DISPLAY_HEIGHT", h)
    _set_env("CUA_VLM_SIZE", res)
    ok, err = _recreate(WECHAT, {"DISPLAY_WIDTH": w, "DISPLAY_HEIGHT": h},
                        wait_healthy=True, timeout=150)
    if not ok:
        return 1, err
    ok, err = _recreate(SPACESD, {"CUA_VLM_SIZE": res}, wait_healthy=False)
    if not ok:
        return 1, err
    return 0, ""


def current_size():
    try:
        for line in open(ENV, encoding="utf-8"):
            if line.startswith("CUA_VLM_SIZE="):
                return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return "1024x768"


def _load_token():
    try:
        for line in open(ENV, encoding="utf-8"):
            if line.startswith("CUA_ENV_TOKEN="):
                return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return ""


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
            rc, err = switch(res)
        except Exception as e:
            return self._send(500, {"ok": False, "err": "switch exception: %s" % e})
        if rc == 0:
            self._send(200, {"ok": True, "size": res,
                             "note": "微信已重启; 若出现登录确认窗需点一次'登录'恢复"})
        else:
            self._send(500, {"ok": False, "err": "switch failed", "out": err})

    def log_message(self, *a):
        pass


TOKEN = _load_token()
if __name__ == "__main__":
    HTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
