#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""wxlib.py — wechat-use-kiri 固化功能库（agent 无关）。

把本栈反复验证过的功能封装成可复用函数，供任何 agent（DSH / Claude Code /
Codex / Grok / 通用 MCP 客户端）导入调用。对应仓库 `WalkyL/wechat-use-kiri`，
方法学见 `skills/wechat-use/SKILL.md`。

通道（本库直接调用，不依赖 DSH 插件）：
  MCP   :3211/mcp   (Streamable HTTP, Bearer)   — 窗口/点击/输入/bring_to_front
  VLM桥 :3213        (GET /capture, /vlm/describe|ground|locate)
  分辨率 :3214        (GET/POST /resolution)
  锁    :5802         (/acquire /renew /release /status)

关键纪律（实测，勿破）：
  - token 走环境变量 CUA_ENV_TOKEN（不硬编码）。
  - 所有 tools/call 复用同一 Mcp-Session-Id（单连接）；会话 end/被占 → 换新 label。
  - 窗口 window_id 每轮现找（list_windows），禁止硬编码（容器重建会换号）。
  - CJK 必须 clipboard_write + ctrl+v（前台）。
  - 截图用 /capture（ffmpeg x11grab），不要依赖 get_window_state 内置截图
    （跨容器 XSHM EACCES，附录 A）。
  - 小程序窗口（WeChatAppEx）点开后被主窗盖住（openbox 不 raise 新映射窗）
    → 必须 bring_to_front。
  - shm 修复：compose wechat 服务 shm_size ≥ 128m（96m/64m 白屏）。

用法:
  from wxlib import WeChat
  wx = WeChat(token=os.environ['CUA_ENV_TOKEN'])
  wx.login_recover()
  win = wx.open_miniprogram()          # -> {'pid','window_id',...}
  jt  = wx.search_and_open('京通')     # -> 京通窗口 dict
  if wx.is_white(wx.capture()): ...    # 白屏检测
"""

import base64
import json
import os
import re
import time
import urllib.error
import urllib.request

# ---------------------------------------------------------------- constants
HOST = os.environ.get('WX_KIRI_HOST', '192.168.1.35')
MCP_URL = 'http://%s:3211/mcp' % HOST
VLM_URL = 'http://%s:3213' % HOST
RES_URL = 'http://%s:3214' % HOST
LOCK_URL = 'http://%s:5802' % HOST
PROTOCOL = '2025-06-18'
WHITE_THRESHOLD = 0.995      # 全白占比判定阈值（is_white）
SHM_MIN = 128 * 1024 * 1024  # 确认可用下限（96m/64m 白屏）
CV_THRESHOLD = 0.62          # cv2.matchTemplate 阈值（唯一精确坐标路径）
MP_ICON_TEMPLATE = 'wx_side_06_miniprogram_off.png'
LOGIN_BTN = (140, 300)       # 登录确认窗按钮（窗口本地，900x1280 实测）


def _token():
    t = os.environ.get('CUA_ENV_TOKEN')
    if not t:
        raise RuntimeError('env CUA_ENV_TOKEN required')
    return t


def _post_json(url, body, headers=None, timeout=60):
    req = urllib.request.Request(url, data=json.dumps(body).encode('utf-8'),
                                 method='POST')
    req.add_header('Content-Type', 'application/json')
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read(), dict(r.headers)


def _get(url, headers=None, timeout=60):
    req = urllib.request.Request(url, method='GET')
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read(), dict(r.headers)


class WeChat:
    """微信容器桌面操作客户端（MCP + VLM + 分辨率 + 锁）。"""

    def __init__(self, host=HOST, token=None, label='wx'):
        self.host = host
        self.token = token or _token()
        # 进程唯一 base label（防与其他进程会话标签冲突）
        self.base_label = '%s_%d' % (label, os.getpid())
        self._sid = None
        self._label = self.base_label
        self._label_seq = 0

    # ------------------------------------------------------------ MCP core
    def _headers(self):
        return {'Authorization': 'Bearer %s' % self.token}

    def _mcp_headers(self):
        h = self._headers()
        h['Content-Type'] = 'application/json'
        h['Accept'] = 'application/json, text/event-stream'
        if self._sid:
            h['Mcp-Session-Id'] = self._sid
        return h

    def _ensure_session(self):
        if self._sid:
            return
        body = {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
                'params': {'protocolVersion': PROTOCOL, 'capabilities': {},
                           'clientInfo': {'name': 'wxlib', 'version': '1.0'}}}
        st, data, hdrs = _post_json(MCP_URL, body, self._headers(), timeout=30)
        self._sid = hdrs.get('Mcp-Session-Id') or hdrs.get('mcp-session-id')
        if not self._sid:
            raise RuntimeError('no Mcp-Session-Id in initialize response')
        notif = {'jsonrpc': '2.0', 'method': 'notifications/initialized'}
        _post_json(MCP_URL, notif, self._mcp_headers(), timeout=15)

    def fresh_label(self):
        """换新会话标签（每轮新 label，防 'live on another connection'）。"""
        self._label_seq += 1
        self._label = '%s%d' % (self.base_label, self._label_seq)
        return self._label

    def tool(self, name, args=None, retry=True):
        """调用 MCP 工具；会话被占/end 时换新 label 重试一次。"""
        args = dict(args or {})
        args.setdefault('session', self._label)
        self._ensure_session()
        body = {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
                'params': {'name': name, 'arguments': args}}
        st, data, _ = _post_json(MCP_URL, body, self._mcp_headers(), timeout=90)
        try:
            j = json.loads(data.decode('utf-8'))
        except Exception:
            j = {}
        # 会话被占/end → 换新 label 重试一次
        if retry and (j.get('isError') or 'live on another connection' in
                      (j.get('error') or {}).get('message', '') or
                      'another connection' in data.decode('utf-8', 'ignore')):
            self._sid = None
            self.fresh_label()
            args['session'] = self._label   # 关键：用新 label
            self._ensure_session()
            body['params']['arguments'] = args
            st, data, _ = _post_json(MCP_URL, body, self._mcp_headers(),
                                     timeout=90)
            j = json.loads(data.decode('utf-8'))
        if j.get('isError'):
            raise RuntimeError('MCP %s error: %s' % (name, j))
        # tools/call 结果
        res = j.get('result', {})
        sc = res.get('structuredContent')
        if sc is not None:
            return sc
        txt = ''
        for c in res.get('content', []):
            if c.get('type') == 'text':
                txt += c.get('text', '')
        return txt

    # ------------------------------------------------------------ windows
    def list_windows(self, app=None):
        args = {'app': app} if app else {}
        out = self.tool('list_windows', args)
        return out.get('windows', []) if isinstance(out, dict) else out

    def find_window(self, title=None, app=None):
        """按 title 精确或 app 名匹配；返回 dict 或 None。"""
        for w in self.list_windows(app):
            if title and w.get('title') == title:
                return w
            if app and w.get('app_name') == app:
                return w
        return None

    def get_window_state(self, pid, win, **kw):
        kw.setdefault('pid', pid)
        kw.setdefault('window_id', win)
        return self.tool('get_window_state', kw)

    def bring_to_front(self, pid, win):
        return self.tool('bring_to_front', {'pid': pid, 'window_id': win})

    # ------------------------------------------------------------ input
    def click(self, pid, win, x, y, foreground=True, bind=True):
        # 同会话需先 get_window_state 绑定截图上下文（否则 screenshot_context_missing）
        if bind:
            try:
                st = self.get_window_state(pid, win, max_elements=5)
                # cua-driver click x/y 是 get_window_state 截图帧；大屏(>1.15MP)
                # 截图被缩放(frame_scale<1, 如 1280x1280 -> 0.8375)。CV2 /capture
                # 给的是全帧坐标，必须乘 frame_scale 换算到截图帧，否则点击偏移
                # (实测 1280x1280 点 (32,355) 落到 (38,424))。
                fs = (st or {}).get('frame_scale') \
                    if isinstance(st, dict) else None
                if fs and fs != 1.0:
                    x, y = x * fs, y * fs
            except Exception:
                pass
        return self.tool('click', {'pid': pid, 'window_id': win, 'x': x,
                                   'y': y,
                                   'delivery_mode': 'foreground' if foreground
                                   else 'background'})

    def paste(self, text):
        self.tool('clipboard_write', {'text': text})
        return self.tool('hotkey', {'keys': ['ctrl', 'v'],
                                    'delivery_mode': 'foreground'})

    def press(self, keys, modifiers=None, foreground=True):
        args = {'keys': keys, 'delivery_mode': 'foreground' if foreground
                else 'background'}
        if modifiers:
            args['modifiers'] = modifiers
        return self.tool('hotkey', args)

    def scroll(self, pid, win, x, y, dy=3):
        return self.tool('scroll', {'pid': pid, 'window_id': win, 'x': x,
                                    'y': y, 'deltaLinesX': 0, 'deltaLinesY': dy})

    # ------------------------------------------------------------ capture / vlm
    def capture(self):
        """GET :3213/capture -> PNG bytes（ffmpeg x11grab，可靠）。"""
        st, data, _ = _get('%s/capture' % VLM_URL, self._headers(), timeout=90)
        j = json.loads(data.decode('utf-8'))
        return base64.b64decode(j['png'])

    def vlm(self, endpoint, query, **extra):
        body = {'query': query}
        body.update(extra)
        st, data, _ = _post_json('%s/vlm/%s' % (VLM_URL, endpoint), body,
                                 self._headers(), timeout=180)
        j = json.loads(data.decode('utf-8'))
        return j.get('text') or j.get('templates') or j

    def describe(self, query):
        return self.vlm('describe', query)

    def locate(self, query, templates_b64, anchors=None):
        """/vlm/locate；templates_b64 = [b64,...]；返回模板框列表。"""
        body = {'query': query, 'templates': templates_b64}
        if anchors:
            body['anchors'] = anchors
        st, data, _ = _post_json('%s/vlm/locate' % VLM_URL, body,
                                 self._headers(), timeout=180)
        return json.loads(data.decode('utf-8')).get('templates', [])

    # ------------------------------------------------------------ resolution / lock
    def resolution(self, size=None):
        h = self._headers()
        if size:
            body = json.dumps({'size': size}).encode('utf-8')
            req = urllib.request.Request('%s/resolution' % RES_URL,
                                         data=body, method='POST')
            req.add_header('Content-Type', 'application/json')
            for k, v in h.items():
                req.add_header(k, v)
            with urllib.request.urlopen(req, timeout=180) as r:
                return json.loads(r.read().decode('utf-8'))
        st, data, _ = _get('%s/resolution' % RES_URL, h, timeout=30)
        return json.loads(data.decode('utf-8'))

    def lock(self, holder, ttl=600):
        return self._lock_req('acquire', holder, ttl)

    def renew(self, holder, ttl=600):
        return self._lock_req('renew', holder, ttl)

    def unlock(self, holder):
        return self._lock_req('release', holder)

    def _lock_req(self, op, holder, ttl=None):
        body = {'holder': holder}
        if ttl:
            body['ttl'] = ttl
        st, data, _ = _post_json('%s/%s' % (LOCK_URL, op), body, {}, timeout=15)
        return json.loads(data.decode('utf-8'))

    # ------------------------------------------------------------ image helpers
    @staticmethod
    def is_white(png, threshold=WHITE_THRESHOLD):
        """白屏检测：近似全白占比 >= threshold。png = bytes。"""
        try:
            import io
            from PIL import Image
            im = Image.open(io.BytesIO(png)).convert('RGB').resize((80, 80))
            px = list(im.getdata())
            white = sum(1 for r, g, b in px if r > 235 and g > 235 and b > 235)
            return white / len(px) >= threshold
        except Exception:
            return False

    @staticmethod
    def cv_locate(capture_png, template_png, threshold=CV_THRESHOLD,
                  dedup=40):
        """cv2.matchTemplate 唯一精确坐标路径。返回 [(cx,cy,score),...]。"""
        try:
            import io
            import cv2
            import numpy as np
            cap = cv2.imdecode(np.frombuffer(capture_png, np.uint8),
                               cv2.IMREAD_COLOR)
            tpl = cv2.imdecode(np.frombuffer(template_png, np.uint8),
                               cv2.IMREAD_COLOR)
            if cap is None or tpl is None:
                return []
            res = cv2.matchTemplate(cap, tpl, cv2.TM_CCOEFF_NORMED)
            th, tw = tpl.shape[:2]
            ys, xs = np.where(res >= threshold)
            pts = [(float(x), float(y), float(res[y, x]))
                   for x, y in zip(xs, ys)]
            pts.sort(key=lambda v: -v[2])
            out = []
            for x, y, s in pts:
                cx, cy = x + tw / 2, y + th / 2
                if all(abs(cx - ox) > dedup or abs(cy - oy) > dedup
                       for ox, oy, _ in out):
                    out.append((cx, cy, s))
            return out
        except Exception:
            return []

    # ------------------------------------------------------------ solidified flow
    def login_recover(self, retries=3):
        """容器重建后出'登录确认窗'(280x380) → 点'登录'恢复。返回 bool。"""
        for _ in range(retries):
            try:
                w = self.find_window(app='wechat')
                if w and (w.get('width', 0) > 600):
                    return True  # 已主窗
                win = self.find_window(title='微信', app='wechat')
                if win:
                    self.get_window_state(win['pid'], win['window_id'])
                    self.click(win['pid'], win['window_id'], *LOGIN_BTN)
                    time.sleep(8)
            except Exception:
                time.sleep(3)
        return False

    def open_miniprogram(self, template_path=MP_ICON_TEMPLATE):
        """点侧栏小程序图标（cv2 模板）→ 小程序窗开（被盖）→ bring_to_front。

        返回小程序窗 dict（app=WeChatAppEx）或 None。
        """
        cap = self.capture()
        wx = self.find_window(app='wechat')
        if not wx:
            return None
        # 用几何公式兜底（config/layout.json: icon_x=14, 顶部 6 个中心 y 固定）
        cand = self.cv_locate(cap, open(template_path, 'rb').read()) \
            if os.path.exists(template_path) else []
        if cand:
            cx, cy, _ = cand[0]
        else:
            cx, cy = 32, 355  # 900x1280 实测；其他分辨率按 layout.json 公式
        self.click(wx['pid'], wx['window_id'], cx, cy)
        time.sleep(8)
        for _ in range(5):
            win = self.find_window(app='WeChatAppEx')
            if win:
                self.bring_to_front(win['pid'], win['window_id'])
                return win
            time.sleep(2)
        return None

    def search_and_open(self, name, search_box=None, result=None,
                        template_path=None):
        """搜索小程序并打开（搜索框→键入→回车→点结果→带前）。返回新窗 dict。

        实测（2026-12-29 京通）：键入名称 + 回车比点'使用过'历史可靠（能搜到
        未用过的）。search_box/result 为窗口本地像素；默认 None → 按当前分辨率
        从 config/layout_<res>.json 读 mp_search（search_box/result_first），
        无配置则回退 900x1280 实测 (683,70)/(207,180)。
        """
        mp = self.find_window(app='WeChatAppEx')
        if not mp:
            mp = self.open_miniprogram(template_path)
            if not mp:
                return None
        # 按分辨率读 mp_search（config/layout_<res>.json）
        if search_box is None or result is None:
            try:
                res = '%dx%d' % (mp.get('width', 0), mp.get('height', 0))
                cfg = json.load(open('config/layout_%s.json' % res))
                ms = cfg.get('mp_search') or {}
                search_box = search_box or tuple(ms['search_box'])
                result = result or tuple(ms['result_first'])
            except Exception:
                pass
        search_box = search_box or (683, 70)
        result = result or (207, 180)
        self.get_window_state(mp['pid'], mp['window_id'])
        self.click(mp['pid'], mp['window_id'], *search_box)
        time.sleep(1)
        self.paste(name)
        time.sleep(1)
        self.press(['Return'])
        time.sleep(3)
        self.click(mp['pid'], mp['window_id'], *result)
        time.sleep(10)
        # 新窗（title=name）开 → 带前
        for _ in range(5):
            for w in self.list_windows():
                if w.get('title') == name and w.get('app_name') == 'WeChatAppEx':
                    self.bring_to_front(w['pid'], w['window_id'])
                    return w
            time.sleep(2)
        return None


def shm_bytes(host_exec=None):
    """容器 /dev/shm 字节数；host_exec 是可执行 'docker exec ... df -h /dev/shm'
    的 callable（agent 提供），否则返回 None。"""
    if not host_exec:
        return None
    try:
        out = host_exec('docker exec wechat-use-kiri-wechat-1 sh -c "df -k /dev/shm | tail -1"')
        # df -k: "shm 131072 1234 129838 1% /dev/shm" -> size = 2nd numeric field
        fields = (out or '').split()
        return int(fields[1]) * 1024 if len(fields) >= 2 else None
    except Exception:
        return None


def crash_count(host_exec=None):
    """crashinfo completed *.dmp 计数（基线比较判新崩）。"""
    if not host_exec:
        return None
    try:
        out = host_exec('docker exec wechat-use-kiri-wechat-1 sh -c "ls /config/.xwechat/crashinfo/completed/*.dmp 2>/dev/null | wc -l"')
        return int((out or '0').strip().splitlines()[-1])
    except Exception:
        return None


if __name__ == '__main__':
    import sys
    wx = WeChat()
    cmd = sys.argv[1] if len(sys.argv) > 1 else 'probe'
    if cmd == 'probe':
        print('host=%s label=%s' % (wx.host, wx.fresh_label()))
        for w in wx.list_windows():
            print(w)
    elif cmd == 'capture':
        open(sys.argv[2], 'wb').write(wx.capture())
        print('saved', sys.argv[2])
    elif cmd == 'wins':
        for w in wx.list_windows():
            print(w)
