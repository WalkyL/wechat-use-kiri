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
MP_ICON_TEMPLATE = 'templates/shared/wx_side_06_miniprogram_off.png'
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
        """按 title 精确 + app 名匹配（AND）；返回 dict 或 None。"""
        for w in self.list_windows(app):
            if title and w.get('title') != title:
                continue
            if app and w.get('app_name') != app:
                continue
            return w
        return None

    def get_window_state(self, pid, win, **kw):
        kw.setdefault('pid', pid)
        kw.setdefault('window_id', win)
        return self.tool('get_window_state', kw)

    def bring_to_front(self, pid, win):
        return self.tool('bring_to_front', {'pid': pid, 'window_id': win})

    # ------------------------------------------------------------ input
    def click(self, pid, win, x=None, y=None, foreground=True, bind=True,
              element_token=None, ui_tree_revision=None):
        """点击。默认 x/y（窗口本地像素，frame_scale 自动换算）；或 element_token
        （AT-SPI 元素，get_window_state 树行 [N] → "<snapshot_id>:N"，优先）。
        """
        args = {'pid': pid, 'window_id': win,
                'delivery_mode': 'foreground' if foreground else 'background'}
        if element_token:
            args['element_token'] = element_token
            if ui_tree_revision:
                args['ui_tree_revision'] = ui_tree_revision
        else:
            if x is None or y is None:
                raise ValueError('click: 需要 x/y 或 element_token')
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
            args['x'], args['y'] = x, y
        return self.tool('click', args)

    # ------------------------------------------------------------ AT-SPI tree
    def atspi_tree(self, pid, win, max_elements=2000, query=None):
        """get_window_state 树 → [(row_idx, role, label, cx, cy, token, line)].
        token = "<snapshot_id>:<row_idx>"（AT-SPI 元素句柄）。
        query: 传给 get_window_state 的 case-insensitive 子串过滤。
        """
        kw = {'max_elements': max_elements}
        if query:
            kw['query'] = query
        st = self.get_window_state(pid, win, **kw)
        md = st.get('tree_markdown') or ''
        snap = st.get('snapshot_id') or ''
        out = []
        for line in md.splitlines():
            m = re.match(r'\s*-\s*\[(\d+)\]\s+([^\]]*?)\s+"([^"]*)"', line)
            if not m:
                continue
            idx, role, label = m.group(1), m.group(2).strip(), m.group(3)
            fm = re.search(r'@\((\d+),(\d+)\)\s+(\d+)x(\d+)', line)
            cx = cy = None
            if fm:
                x, y, w, h = map(int, fm.groups())
                cx, cy = x + w // 2, y + h // 2
            out.append((int(idx), role, label, cx, cy,
                        '%s:%s' % (snap, idx), line.strip()))
        return st, out

    def atspi_click(self, pid, win, names, role=None, max_elements=2000,
                    exact=False):
        """AT-SPI 树找匹配元素 → element_token 点击。默认两遍：先精确
        (label == names 之一)，再子串 (n in label)。避免标题类元素误配
        (如 "京通_搜索" 含 "京通" 却非结果卡片)。返回 (ok, label, token)。
        """
        st, els = self.atspi_tree(pid, win, max_elements=max_elements)
        if st.get('degraded'):
            return False, None, None
        passes = [True, False] if not exact else [True]
        for exact_pass in passes:
            for idx, r, label, cx, cy, token, line in els:
                if role is not None and r != role:
                    continue
                hit = (label in names) if exact_pass else \
                      any(n in label for n in names)
                if hit:
                    self.click(pid, win, element_token=token,
                               ui_tree_revision=st.get('ui_tree_revision'))
                    return True, label, token
        return False, None, None

    def paste(self, text, pid=None, win=None):
        """CJK 必须走剪贴板：clipboard_write + Ctrl+V（前台，窗口定位）。
        pid/win 给出时 hotkey 定向该窗口（避免输入落到其他焦点窗口）。"""
        self.tool('clipboard_write', {'text': text})
        args = {'keys': ['ctrl', 'v'], 'delivery_mode': 'foreground'}
        if pid is not None and win is not None:
            args['pid'], args['window_id'] = pid, win
        return self.tool('hotkey', args)

    def press(self, keys, modifiers=None, foreground=True, pid=None, win=None):
        args = {'keys': keys, 'delivery_mode': 'foreground' if foreground
                else 'background'}
        if modifiers:
            args['modifiers'] = modifiers
        if pid is not None and win is not None:
            args['pid'], args['window_id'] = pid, win
        return self.tool('hotkey', args)

    def run_steps(self, steps, pid=None, win=None, session=None,
                  foreground_fallback=True, observe=None):
        """run_steps 单批（窗口保持激活，输入可靠送达；foreground_fallback
        处理 Electron/忽略后台输入的应用）。steps=[{tool,args},...]。
        observe: None 跳过；dict 为 get_window_state 参数（或 {} 默认）。
        """
        args = {'steps': steps, 'foreground_fallback': foreground_fallback}
        if pid is not None and win is not None:
            args['pid'], args['window_id'] = pid, win
        if session:
            args['session'] = session
        if observe is not None:
            args['observe'] = observe
        try:
            return self.tool('run_steps', args, retry=False)
        except RuntimeError as e:
            # 焦点恢复失败等非致命：输入可能已送达，仅记录
            if 'focus' in str(e).lower() or 'not_restored' in str(e).lower():
                return {'error': str(e)}
            raise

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
        """点侧栏小程序图标 → 小程序窗开（被盖）→ bring_to_front。

        AT-SPI 优先：wechat 主窗树 '小程序面板' 按钮 element_token 点击
        （用户要求"能利用辅助树的就用辅助树"）；树退化/未找到 → 回退
        cv2 模板定位（templates/shared/wx_side_06_miniprogram_off.png）+
        几何公式（config/layout.json icon_x=14, 顶部中心 y 固定）。

        返回小程序窗 dict（app=WeChatAppEx）或 None。
        """
        wx = self.find_window(app='wechat')
        if not wx:
            return None
        # 面板已开 → 直接带前返回（避免 toggle 关掉已有面板）
        panel = self.find_window(app='WeChatAppEx')
        if panel:
            self.bring_to_front(panel['pid'], panel['window_id'])
            return panel
        ok, _, _ = self.atspi_click(wx['pid'], wx['window_id'],
                                    ['小程序面板'])
        if not ok:
            # 回退：cv2 模板 → 几何公式
            cand = []
            if template_path and os.path.exists(template_path):
                cand = self.cv_locate(self.capture(),
                                      open(template_path, 'rb').read())
            cx, cy = (cand[0][0], cand[0][1]) if cand else (32, 355)
            self.click(wx['pid'], wx['window_id'], cx, cy)
        time.sleep(8)
        for _ in range(5):
            win = self.find_window(app='WeChatAppEx')
            if win:
                self.bring_to_front(win['pid'], win['window_id'])
                return win
            time.sleep(2)
        return None

    def open_app(self, name, search_box=None, result=None,
                 template_path=MP_ICON_TEMPLATE, popup=None, retries=3):
        """打开微信小程序-<name>（整体流程，AT-SPI 优先，cv2/几何兜底）。

        流程（AT-SPI 优先，用户要求"能利用辅助树的就用辅助树"）：
          1. 进入小程序入口页：wechat 主窗树 '小程序面板' 按钮 element_token
             点击；树退化 → 回退 cv2.matchTemplate 定位侧栏'小程序'图标
             （templates/shared/wx_side_06_miniprogram_off.png，36px）→ 几何公式。
          2. 搜索：面板树 entry '搜索' → element_token 点击 → 键入 <name>
             （剪贴板 + Ctrl+V）→ 回车；树退化 → 回退 config mp_search.search_box。
          3. 打开：面板树 section '<name>'（精确匹配，避免标题误配）→ 点击；
             树退化 → 回退 config mp_search.result_first。
          4. 带前：把 title=<name> 的 WeChatAppEx 窗带到前端。
          5. popup（可选）：若 mini-program 首屏有提示弹窗（如京通'我知道了'），
             在返回窗前点掉（AT-SPI element_token 点击）。

        参数：search_box/result 为窗口本地像素；None → 按当前分辨率从
        config/layout_<res>.json 读 mp_search。popup = 弹窗按钮标签（如
        '我知道了'）。返回打开的小程序窗 dict（app=WeChatAppEx, title=<name>）
        或 None。
        """
        mp = self.open_miniprogram(template_path)
        if not mp:
            return None
        # 按分辨率读 mp_search（config/layout_<res>.json）作为回退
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
        # --- 搜索（AT-SPI 优先）---
        used_atspi = False
        ok, _, _ = self.atspi_click(mp['pid'], mp['window_id'], ['搜索'],
                                    role='entry')
        if ok:
            used_atspi = True
            time.sleep(1)
            self.paste(name)
            time.sleep(1)
            self.press(['Return'])
            time.sleep(3)
        else:
            self.get_window_state(mp['pid'], mp['window_id'])
            self.click(mp['pid'], mp['window_id'], *search_box)
            time.sleep(1)
            self.paste(name)
            time.sleep(1)
            self.press(['Return'])
            time.sleep(3)
        # --- 打开（AT-SPI 优先）---
        ok = False
        if used_atspi:
            ok, _, _ = self.atspi_click(mp['pid'], mp['window_id'], [name],
                                        role='section')
        if not ok:
            self.click(mp['pid'], mp['window_id'], *result)
        time.sleep(10)
        # --- 新窗（title=name）开 → 带前 ---
        for _ in range(5):
            for w in self.list_windows():
                if w.get('title') == name and w.get('app_name') == 'WeChatAppEx':
                    self.bring_to_front(w['pid'], w['window_id'])
                    if popup:
                        # 弹窗可能仍在加载；重试等待出现后点掉。
                        # popup: str=AT-SPI label；tuple=(x,y) 坐标兜底
                        # （如京通'我知道了'不在 AT-SPI 树，需坐标 (500,1161)）。
                        for _ in range(5):
                            time.sleep(2)
                            pok = False
                            if isinstance(popup, str):
                                pok, _, _ = self.atspi_click(
                                    w['pid'], w['window_id'], [popup])
                                if pok:
                                    break
                            else:
                                self.click(w['pid'], w['window_id'],
                                           popup[0], popup[1])
                                break  # 坐标兜底：点一次即止
                    return w
            time.sleep(2)
        return None

    # 向后兼容别名
    def search_and_open(self, name, search_box=None, result=None,
                        template_path=MP_ICON_TEMPLATE, retries=3):
        return self.open_app(name, search_box=search_box, result=result,
                             template_path=template_path, retries=retries)

    def open_service(self, name, menu=None, search_box=None, result=None,
                     retries=3):
        """打开微信服务号（公众号）-<name> 聊天窗（整体流程，AT-SPI 优先）。

        与 open_app（小程序 WeChatAppEx）不同：服务号打开后是**微信主窗里的
        聊天窗**（app_name='wechat', title=<name>），底部是**菜单按钮**
        （如 就医服务/个人中心）。

        流程（AT-SPI 优先）：
          1. 主窗（title='微信', app='wechat'）树 entry '搜索' → element_token
             点击 → 键入 <name>（剪贴板 + Ctrl+V）→ 回车。
          2. 打开：主窗树 section '<name>'（精确匹配）→ 点击。
          3. 带前：find_window(title=<name>, app='wechat') 聊天窗带到前端。
          4. menu（可选）：聊天窗底部菜单按钮 → service_menu（**坐标点击**——
             服务号底部菜单是自定义绘制，AT-SPI push button 点不动，实测点
             '就医服务' 无效，坐标点击才弹出子菜单）。

        参数：menu = 服务号底部菜单按钮标签（可 str 或 list）。返回聊天窗
        dict（app=wechat, title=<name>）或 None。若 menu 给出但点不到，
        仍返回聊天窗（调用方可再处置）。

        示例：open_service('北京大学人民医院服务号', menu='就医服务')
        """
        main = self.find_window(title='微信', app='wechat')
        if not main:
            return None
        pid, win = main['pid'], main['window_id']
        self.bring_to_front(pid, win)
        time.sleep(1)
        # 按分辨率读 svc_search（config/layout_<res>.json）作为回退
        svc_row = None
        if search_box is None or result is None or svc_row is None:
            try:
                st = self.get_window_state(pid, win, include_tree=False)
                res = '%dx%d' % (st.get('width', 0), st.get('height', 0))
                cfg = json.load(open('config/layout_%s.json' % res))
                ss = cfg.get('svc_search') or {}
                search_box = search_box or tuple(ss['search_box'])
                result = result or tuple(ss['result_first'])
                if svc_row is None and ss.get('svc_row'):
                    svc_row = tuple(ss['svc_row'])
            except Exception:
                pass
        search_box = search_box or (160, 55)
        result = result or (301, 737)
        svc_row = svc_row or (145, 337)
        # --- 搜索（AT-SPI 无 role 优先：entry/text '搜索' 通用；坐标兜底）---
        # 点击搜索框后**分步**：ctrl+a → 剪贴板+Ctrl+V。每步独立调用，
        # **不能用 run_steps 单批**——搜索下拉是瞬态弹窗，会**抢占焦点**，
        # 批内后续 ctrl+v/Return 落在弹窗上，输入丢失（实测 0 字）。
        # 独立调用间 driver 重新定向主窗，输入才可靠。CJK 必须走剪贴板。
        ok, _, _ = self.atspi_click(pid, win, ['搜索'])
        if not ok:
            self.click(pid, win, *search_box)
        time.sleep(1)
        self.press(['ctrl', 'a'], pid=pid, win=win)
        time.sleep(0.5)
        self.paste(name, pid=pid, win=win)
        time.sleep(2.5)  # 等搜索下拉异步加载
        # --- 直接点"服务号"账号行（**不回车**）---
        # 回车会开"搜一搜"web 新窗（WeChatAppEx，title=微信）并**弄坏主窗
        # AT-SPI 树**（degraded → 19 元素，读不到搜索框/会话，实测 2026-12-30），
        # 使后续重搜只能靠坐标。故**先点服务号行**（下拉里服务号红头像：网络
        # 搜索结果灰🔍在上、最近使用小程序红头像在下；红扫描取第一个红
        # cluster）。红扫描失败再 ground，最后 atspi/svc_row。---
        w = self._open_service_row(pid, win, name, svc_row, retries)
        if w:
            if menu:
                self.service_menu(w['pid'], w['window_id'], menu)
            return w
        # --- 兜底1：Enter 直开（精确匹配首选，实测 '北京市海淀医院服务号'
        # 回车即开窗，无需点结果；'北京普惠健康保' 回车开"搜一搜"不直开）---
        self.press(['Return'], pid=pid, win=win)
        time.sleep(4)
        w = self._open_verify(pid, name, retries)
        if w:
            if menu:
                self.service_menu(w['pid'], w['window_id'], menu)
            return w
        # --- 兜底2：回车开的"搜一搜"窗会盖住主窗、弄坏 AT-SPI 树 → 先
        # cleanup_appex('close') 关掉，再重开下拉重试一次（red-scan 优先）---
        try:
            self.cleanup_appex('close')
        except Exception:
            pass
        time.sleep(1)
        self.bring_to_front(pid, win)
        time.sleep(1)
        ok, _, _ = self.atspi_click(pid, win, ['搜索'])
        if not ok:
            self.click(pid, win, *search_box)
        time.sleep(1)
        self.press(['ctrl', 'a'], pid=pid, win=win)
        time.sleep(0.5)
        self.paste(name, pid=pid, win=win)
        time.sleep(2.5)
        return self._open_service_row(pid, win, name, svc_row, retries)

    def _open_service_row(self, pid, win, name, svc_row=(145, 337),
                          retries=3):
        """点搜索下拉"服务号"账号行并验证开窗（red-scan 优先 → ground →
        atspi → svc_row）。前提：搜索下拉已打开（paste 名称后未回车）。
        返回聊天窗 dict（app=wechat, title=name）或 None。
        """
        hit = False
        try:
            loc = self._svc_row_by_icon(pid, win)
            if loc:
                self.click(pid, win, loc[0], loc[1], foreground=True)
                hit = True
        except Exception:
            pass
        if not hit:
            try:
                loc = self.vlm('ground',
                               '搜索下拉中"服务号"分组下名称精确为"%s"的那一行'
                               '（不是网络搜索结果/最近使用/聊天记录），返回'
                               '中心坐标' % name)
                els = loc.get('elements', []) if isinstance(loc, dict) else []
                if els:
                    e = els[0]
                    cx = e.get('x', 0) + e.get('w', 0) // 2
                    cy = e.get('y', 0) + e.get('h', 0) // 2
                    self.click(pid, win, cx, cy, foreground=True)
                    hit = True
            except Exception:
                pass
        if not hit:
            ok, _, _ = self.atspi_click(pid, win, [name])
            if not ok:
                self.click(pid, win, *svc_row)
        time.sleep(5)
        return self._open_verify(pid, name, retries)

    def _svc_row_by_icon(self, pid, win):
        """动态定位搜索下拉"服务号"账号行（**无 VLM，纯像素**）。

        /capture 截图里，搜索下拉的图标列（x 约 0.089-0.139 W @900 宽）第一个
        红色 cluster = 服务号账号红头像：网络搜索结果是灰色 🔍、服务号红头像
        在"最近使用过的小程序"红头像**之上**（实测 2026-12-30 '北京普惠健康保'：
        服务号 (322-353)、小程序 (418-449)，取第一个 → 服务号）。分辨率自适应
        （比例缩放）。返回点击点 (cx, cy)（红头像中心 + 右侧 45px 行文字，落
        行内）或 None（无红色 cluster）。

        前提：调用方已打开搜索下拉（paste 名称后未回车）。下拉不在 AT-SPI 树
        （瞬态弹窗，实测 get_window_state 读不到下拉行），坐标/像素是唯一通道。
        """
        try:
            st = self.get_window_state(pid, win, include_tree=False)
            W = st.get('width') or 900
            H = st.get('height') or 1280
        except Exception:
            W, H = 900, 1280
        png = self.capture()
        import io
        from PIL import Image
        im = Image.open(io.BytesIO(png)).convert('RGB')
        px = im.load()
        x0, x1 = int(0.089 * W), int(0.139 * W)
        y0, y1 = int(0.086 * H), int(0.37 * H)   # ~110..474 @1280
        clusters = []
        cur = None
        for y in range(y0, y1):
            cnt = 0
            xs = []
            for x in range(x0, x1):
                r, g, b = px[x, y]
                if r > 150 and g < 90 and b < 90:
                    cnt += 1
                    xs.append(x)
            if cnt > 3:
                if cur is None:
                    cur = [y, y, xs]
                else:
                    cur[1] = y
                    cur[2] += xs
            else:
                if cur:
                    clusters.append(cur)
                    cur = None
        if cur:
            clusters.append(cur)
        if not clusters:
            return None
        c = clusters[0]
        cy = (c[0] + c[1]) // 2
        cx = (min(c[2]) + max(c[2])) // 2 + int(0.05 * W)  # 行文字（头像右侧）
        return cx, cy

    def _open_verify(self, pid, name, retries=3, menu=None):
        """找 title=name, app=wechat 聊天窗，带前；可选点底部菜单。返回 w 或 None。"""
        for _ in range(retries):
            w = self.find_window(title=name, app='wechat')
            if w:
                self.bring_to_front(w['pid'], w['window_id'])
                if menu:
                    self.service_menu(w['pid'], w['window_id'], menu)
                return w
            time.sleep(2)
        return None

    def service_menu(self, pid, win, labels, menu_cfg=None):
        """点服务号聊天窗底部菜单按钮（**坐标点击**——服务号底部菜单是自定义
        绘制，AT-SPI push button 点不动，实测点'就医服务'无效；坐标点击才弹出
        子菜单，如医学知识/电子票据/就诊人管理/我的订单/个人中心）。

        labels: str 或 list；menu_cfg: {label:(x,y)}，None → config
        `service_menu`（layout_<res>.json）或内置 900×1280 默认。
        返回点中的 label（str）或 None（labels 不在配置则返回 None，不误点）。

        **通用化**：服务号底部菜单恒为 3 个等宽按钮，语义槽位稳定
        （槽0=医院信息/医院概况，槽1=就医服务/就医指南，槽2=个人中心/便民
        服务），坐标与 label 无关、跨账号通用（900×1280 实测
        x=[283,560,833]，y=1269）。匹配：① config 精确表 → ② 语义槽位几何。
        """
        if isinstance(labels, str):
            labels = [labels]
        # ① config 精确表
        cfg = menu_cfg or self._service_menu_cfg(pid, win)
        for lab in labels:
            if lab in cfg:
                self.click(pid, win, *cfg[lab])
                time.sleep(2)
                return lab
        # ② 语义槽位几何（label 无关，跨账号通用）
        slots = {'医院信息': 0, '医院概况': 0,
                 '就医服务': 1, '就医指南': 1,
                 '个人中心': 2, '便民服务': 2}
        try:
            sst = self.get_window_state(pid, win, include_tree=False)
            w = sst.get('width') or 900
            h = sst.get('height') or 1280
        except Exception:
            w, h = 900, 1280
        xs = [int(283 * w / 900), int(560 * w / 900), int(833 * w / 900)]
        y = int(1269 * h / 1280)
        for lab in labels:
            if lab in slots:
                self.click(pid, win, xs[slots[lab]], y)
                time.sleep(2)
                return lab
        return None

    def _service_menu_cfg(self, pid=None, win=None):
        """config `service_menu`（{label:(x,y)}）；读失败返回 900×1280 内置默认。"""
        try:
            if pid and win:
                st = self.get_window_state(pid, win, include_tree=False)
                res = '%dx%d' % (st.get('width', 0), st.get('height', 0))
            else:
                res = '900x1280'
            cfg = json.load(open('config/layout_%s.json' % res))
            sm = cfg.get('service_menu') or {}
            return {k: tuple(v) for k, v in sm.items()}
        except Exception:
            return {'医院信息': (283, 1269), '就医服务': (560, 1269),
                    '个人中心': (833, 1269)}

    def cleanup_appex(self, mode='close', host_exec=None,
                      close_xy=(883, 32), kill_if_still=True,
                      kill_threshold=0):
        """清理 WeChatAppEx 小程序窗/进程（释放内存），保留 wechat 主进程 + 登录。

        mode='close'（默认）：逐个 `bring_to_front` + 点窗右上 ✕（close_xy，
            默认 (883,32) = 900×1280 关闭钮）关窗，WeChatAppEx 窗进程随窗退出。
            kill_if_still=True 且给了 host_exec 且**关后仍有 >kill_threshold 个
            WeChatAppEx 进程** → 自动 kill 兜底（docker exec pkill -9 -f
            WeChatAppEx.real）。注意：kill 后 **wechat 主进程会自动重启
            WeChatAppEx**（实测 after≈10，清不干净）——所以 close 是主路径，
            kill 只是缓解/崩溃恢复兜底。
        mode='kill'：直接 `docker exec ... pkill -9 -f WeChatAppEx.real`
            （崩溃恢复 SOP；wechat 主进程保留、登录不丢）。host_exec 必须提供。
        close_xy：窗口本地关闭钮坐标（不同分辨率可传；frame_scale 自动换算）。
        host_exec：宿主侧 callable（如 `shm_bytes` 的 host_exec 用法），
            kill/兜底需要。

        返回 dict：{before, after, mode, closed:[win_id...], killed:bool}。
        """
        before = self._appex_count(host_exec)
        closed, killed = [], False
        if mode == 'close':
            wins = self.list_windows(app='WeChatAppEx')
            for w in wins:
                pid, win = w['pid'], w['window_id']
                self.bring_to_front(pid, win)
                time.sleep(0.5)
                self.click(pid, win, close_xy[0], close_xy[1],
                           foreground=True)
                closed.append(win)
                time.sleep(1.5)
            if kill_if_still and host_exec:
                time.sleep(2)
                if self._appex_count(host_exec) > kill_threshold:
                    host_exec('docker exec wechat-use-kiri-wechat-1 '
                              'pkill -9 -f WeChatAppEx.real')
                    killed = True
                    time.sleep(3)
        elif mode == 'kill':
            if not host_exec:
                raise ValueError('cleanup_appex(mode="kill") 需要 host_exec')
            host_exec('docker exec wechat-use-kiri-wechat-1 '
                      'pkill -9 -f WeChatAppEx.real')
            killed = True
            time.sleep(3)
        time.sleep(2)
        after = self._appex_count(host_exec)
        return {'before': before, 'after': after, 'mode': mode,
                'closed': closed, 'killed': killed}

    def _appex_count(self, host_exec=None):
        """WeChatAppEx 进程数（host_exec 给则 docker exec pgrep，否则用窗口数）。"""
        if host_exec:
            try:
                out = host_exec('docker exec wechat-use-kiri-wechat-1 '
                                'pgrep -fc WeChatAppEx.real')
                n = int(str(out).strip() or '0')
                return n
            except Exception:
                pass
        return len(self.list_windows(app='WeChatAppEx'))

    # ------------------------------------------------------- 收藏链接批量
    def fav_copy_links(self, out_path='/tmp/fav_links.json', max_rounds=20,
                       main_title='微信', main_width=900, verbose=True):
        """收藏"链接"分类全部文章 URL（复制链接到剪贴板）。
        前置：主窗已停在收藏"链接"分类（本方法 End 滚到底自动遍历）。
        流程：End滚到底（最旧）→ 逐屏 PageUp 向上；每篇：
        get_window_state刷新 → list item element_token 双击 → 文章窗口
        （title=微信, width=900, pid≠主窗）→ 右键tab(200,30) → 复制链接
        (320,68) → 读剪贴板；URL 与上篇重复→重试双击(≤2次)；双击触发
        "退出登录"对话框→scope desktop 点(500,674)取消。
        返回 {标题: url}（每篇增量保存到 out_path）。
        """
        def _main():
            for w in self.list_windows(app='wechat'):
                if w.get('title') == main_title and w.get('width', 0) == main_width:
                    return w
            return None
        def _arts(not_pid):
            return [w for w in self.list_windows(app='wechat')
                    if w.get('title') == main_title and w.get('pid') != not_pid
                    and w.get('width', 0) == main_width]
        def _close_arts(mpid):
            for w in _arts(mpid):
                try:
                    self.bring_to_front(w['pid'], w['window_id']); time.sleep(.4)
                    self.get_window_state(w['pid'], w['window_id'], max_elements=5)
                    self.click(w['pid'], w['window_id'], 871, 20); time.sleep(1.2)
                except Exception:
                    pass
        def _copy(awin):
            pid, win = awin['pid'], awin['window_id']
            self.bring_to_front(pid, win); time.sleep(.5)
            self.press(['Escape'], pid=pid, win=win); time.sleep(.3)
            self.get_window_state(pid, win, max_elements=5)
            self.tool('right_click', {'pid': pid, 'window_id': win, 'x': 200,
                                      'y': 30, 'delivery_mode': 'foreground'})
            time.sleep(1.5)
            self.get_window_state(pid, win, max_elements=5)
            self.click(pid, win, 320, 68); time.sleep(1)
            r = self.tool('clipboard_read', {'include_text': True})
            return r.get('text') if isinstance(r, dict) else None
        def _items(mpid, mwin):
            st = self.get_window_state(mpid, mwin, max_elements=5000)
            md = st.get('tree_markdown') or ''
            snap = st.get('snapshot_id') or ''
            out = []
            for line in md.splitlines():
                mm = re.match(r'\s*-\s*\[(\d+)\]\s+list item\s+"(链接[^"]*)"'
                              r'\s+.*@\((\d+),(\d+)\)\s+(\d+)x(\d+)', line)
                if mm:
                    y = int(mm.group(4))
                    if 40 < y < 1250 and len(mm.group(2)) > 6:
                        out.append((mm.group(1), mm.group(2),
                                    '%s:%s' % (snap, mm.group(1))))
            return out
        mw = _main()
        if not mw:
            return {}
        mpid, mwin = mw['pid'], mw['window_id']
        _close_arts(mpid)
        self.bring_to_front(mpid, mwin); time.sleep(1)
        self.click(mpid, mwin, 700, 600, foreground=True); time.sleep(.4)
        self.press(['End'], pid=mpid, win=mwin, foreground=True); time.sleep(2)
        results, prev = {}, None
        for _rnd in range(max_rounds):
            items = _items(mpid, mwin)
            new = [it for it in items if it[1] not in results]
            if not new:
                self.bring_to_front(mpid, mwin); time.sleep(.5)
                self.click(mpid, mwin, 700, 600, foreground=True); time.sleep(.4)
                self.press(['PageUp'], pid=mpid, win=mwin, foreground=True); time.sleep(1.5)
                it2 = _items(mpid, mwin)
                if [i[1] for i in it2] == [i[1] for i in items]:
                    break
                continue
            for idx, title, token in new:
                url = None
                for _a in range(3):
                    st = self.get_window_state(mpid, mwin, max_elements=200)
                    snap = st.get('snapshot_id') or ''
                    self.tool('click', {'pid': mpid, 'window_id': mwin,
                                        'element_token': '%s:%s' % (snap, idx),
                                        'delivery_mode': 'foreground', 'count': 2})
                    time.sleep(4.5)
                    aws = _arts(mpid)
                    if not aws:
                        d = self.vlm('describe',
                                     'Is there a logout 退出登录 dialog visible?')
                        if '退出登录' in str(d):
                            self.tool('click', {'scope': 'desktop', 'x': 500,
                                                'y': 674,
                                                'delivery_mode': 'foreground'})
                            time.sleep(1.5)
                        continue
                    url = _copy(aws[-1])
                    if url and url != prev:
                        break
                    _close_arts(mpid)
                    self.bring_to_front(mpid, mwin); time.sleep(1)
                if url:
                    results[title] = url
                    prev = url
                _close_arts(mpid)
                self.bring_to_front(mpid, mwin); time.sleep(1)
                try:
                    json.dump(results, open(out_path, 'w'), ensure_ascii=False)
                except Exception:
                    pass
        return results

    # ------------------------------------------------------------ 会话 / 消息
    def _main_pidwin(self):
        """主窗（title=微信, app_name=wechat）pid/win。容器重建会换号，
        每轮现找。注意：WeChatAppEx 视频号/小程序窗口 title 也可能是
        '微信'，必须按 app_name=='wechat' 过滤。"""
        for w in self.list_windows():
            if (w.get('title') == '微信'
                    and str(w.get('app_name')) == 'wechat'):
                return w['pid'], w['window_id']
        for w in self.list_windows():
            if w.get('title') == '微信':
                return w['pid'], w['window_id']
        return None, None

    def _open_chat(self, name, search_box=(120, 57), fallback=(150, 352),
                   wait=2.5, open_wait=3.0):
        """打开聊天会话：ground 定位左侧聊天列表中的 name -> 点击。
        实测 2026-12-30：搜索框 paste 不再触发搜索（残留状态），改走
        聊天列表 ground 为主（可靠，文件传输助手为列表首项）；列表不
        可见（滚动出屏）时兜底搜索框 + ground，再不中 fallback 坐标。
        ground 返回 capture 全帧像素（900x1280），wxlib.click 按
        frame_scale 换算到截图帧。返回 (pid, win) 或 (None, None)。
        """
        pid, win = self._main_pidwin()
        if not pid:
            return None, None
        self.bring_to_front(pid, win)
        time.sleep(0.8)
        # 注意：不可按 Escape —— 实测 2026-12-30 微信主窗按 Escape 会弹出
        # "退出登录"确认框（危险）。搜索框残留改用点击搜索框+ctrl+a+Backspace
        # 清理（方式2内），聊天列表 ground 不需要 Escape。
        hit = False
        # 方式1（主）：聊天列表 ground + 点击 + 验证聊天已打开（最多3次）
        for attempt in range(3):
            try:
                loc = self.vlm('ground',
                               '左侧聊天会话列表中名称为"%s"的那一项'
                               '（会话行：头像+名称+时间+摘要，整行可点击，'
                               '非搜索下拉建议），点击打开该聊天，'
                               '返回整行中心坐标' % name)
                els = loc.get('elements', []) if isinstance(loc, dict) else []
                if not els:
                    break
                e = els[0]
                cx = e.get('x', 0) + e.get('w', 0) // 2
                cy = e.get('y', 0) + e.get('h', 0) // 2
                self.click(pid, win, cx, cy, foreground=True)
                time.sleep(2)
                if self._chat_open(pid, win, name):
                    hit = True
                    break
                print('  _open_chat attempt %d: ground click missed, retry'
                      % attempt, flush=True)
            except Exception:
                pass
        # 方式2（兜底）：搜索框 + ground（会话滚动出屏时）
        if not hit:
            try:
                self.click(pid, win, *search_box, foreground=True)
                time.sleep(1.0)
                # 清搜索框残留（防拼接）——ctrl+a 全选 + Backspace 删除
                self.press(['ctrl', 'a'], pid=pid, win=win)
                time.sleep(.3)
                self.press(['Backspace'], pid=pid, win=win)
                time.sleep(.5)
                self.paste(name)
                time.sleep(wait)
                loc = self.vlm('ground',
                               '搜索结果列表中名称精确为"%s"的那一项'
                               '（在"功能"分组下，绿色图标，不是"%s打开"、'
                               '"%s图片转文字"等扩展建议，也不是视频号文章），'
                               '点击打开聊天会话，返回中心坐标'
                               % (name, name, name))
                els = loc.get('elements', []) if isinstance(loc, dict) else []
                if els:
                    e = els[0]
                    cx = e.get('x', 0) + e.get('w', 0) // 2
                    cy = e.get('y', 0) + e.get('h', 0) // 2
                    self.click(pid, win, cx, cy, foreground=True)
                    hit = self._chat_open(pid, win, name)
            except Exception:
                pass
        if not hit:
            self.click(pid, win, *fallback, foreground=True)
        time.sleep(open_wait)
        return pid, win

    def send_message(self, name, text, input_box=(450, 1220)):
        """发送文本给联系人/群/服务号（搜索 -> 打开 -> 点输入框 -> 剪贴板
        CJK -> Enter 发送）。实测：Enter 发送有效，点"发送"按钮无效。
        返回 {ok, verify}。
        """
        pid, win = self._open_chat(name)
        if not pid:
            return {'ok': False, 'reason': 'no main window'}
        self.click(pid, win, *input_box, foreground=True)
        time.sleep(1.0)
        self.paste(text)
        time.sleep(1.0)
        self.press(['Return'])
        time.sleep(3.0)
        verify = ''
        try:
            verify = self.describe(
                '消息区最底部一条消息是否包含"%s"？输入框是否已清空？'
                '简短回答。' % text[:20])
        except Exception:
            pass
        return {'ok': True, 'verify': verify}

    def read_messages(self, name, n=8, search_box=(120, 57)):
        """打开会话 -> 读右侧"消息"列表（**AT-SPI 优先**，确定性、快）。
        AT-SPI 树把每条消息暴露为 role='list item'（label=文本，x>300 右侧
        消息区）；时间戳（HH:MM / 星期X HH:MM）过滤掉。ground 仅作兜底
        （实测 2026-12-30：AT-SPI 秒级 12 条；ground 30.7s 且混入顶部
        "AI搜索每月白送"推荐卡，不准）。只收消息区（x>300）。
        返回 {ok, messages: [text,...], elements: [...]}。"""
        import re as _re
        pid, win = self._open_chat(name, search_box)
        if not pid:
            return {'ok': False, 'reason': 'no main window'}
        ts_pat = _re.compile(
            r'^(?:\d{1,2}:\d{2}|星期[一二三四五六日天]\s*\d{1,2}:\d{2})$')
        msgs = []
        for attempt in range(3):
            try:
                st, els = self.atspi_tree(pid, win, max_elements=2500)
                cur = []
                for idx, r, label, cx, cy, token, line in els:
                    if r == 'list item' and cx and cx > 300 and label:
                        text = (label or '').strip()
                        if text and not ts_pat.match(text):
                            cur.append({'text': text, 'x': cx, 'y': cy})
                if cur:
                    msgs = cur
                    break
            except Exception:
                pass
            time.sleep(2)
        if not msgs:
            # ground 兜底（AT-SPI 读不到消息区时）
            for attempt in range(2):
                try:
                    loc = self.vlm('ground',
                                   '右侧聊天记录区（顶部标题下方到底部输入框'
                                   '上方）的每条消息文本。只返回消息文本元素。')
                    els = (loc.get('elements', [])
                           if isinstance(loc, dict) else [])
                    msgs = [{'text': (e.get('text') or '').strip(),
                             'x': e.get('x'), 'y': e.get('y')}
                            for e in els
                            if (e.get('x') or 0) > 300
                            and len((e.get('text') or '').strip()) > 1]
                    if msgs:
                        break
                except Exception:
                    pass
                time.sleep(2)
        msgs.sort(key=lambda m: (m.get('y') or 0, m.get('x') or 0))
        texts = [m['text'] for m in msgs]
        return {'ok': True, 'messages': texts[-n:], 'elements': msgs}

    def _dlg_open(self):
        """微信文件对话框（GTK"选择文件"/"打开"）是否开着。"""
        return self._find_dlg() is not None

    def _find_dlg(self):
        """返回文件对话框窗口（title 含"选择文件"/"打开"）或 None。"""
        for w in self.list_windows():
            t = str(w.get('title', ''))
            if '选择文件' in t or '打开' in t:
                return w
        return None

    def _chat_open(self, pid, win, name):
        """聊天是否已打开：AT-SPI 查询 name，若出现在右面板 (cx>500，
        聊天输入框占位/标题) 则为已打开。返回 bool。"""
        try:
            st, els = self.atspi_tree(pid, win, max_elements=120, query=name)
        except Exception:
            return False
        for idx, r, label, cx, cy, token, line in els:
            if label and name in label and cx is not None and cx > 500:
                return True
        return False

    def _click_send(self, pid, win):
        """点右下角"发送"按钮，把输入框附件区待发送文件真正发出。
        AT-SPI 精确匹配 label=='发送'（防误配"发送表情/发送收藏"），
        兜底坐标 (878,1260)。"""
        try:
            st, els = self.atspi_tree(pid, win, max_elements=2000,
                                      query='发送')
            for idx, r, label, cx, cy, tok, line in els:
                if r == 'push button' and label == '发送':
                    self.click(pid, win, element_token=tok,
                               ui_tree_revision=st.get('ui_tree_revision'))
                    return True
        except Exception:
            pass
        self.click(pid, win, 878, 1260, foreground=True)
        return True

    def send_file(self, name, path, input_box=(450, 1220),
                  file_btn=(402, 1249)):
        """发送文件/附件（微信 Linux headless 容器，真实文件）。
        实测 2026-12-30：微信📁(文件)按钮 = **(402,1249)**（此前 1226 偏上
        23px 未点中），点击弹出**原生 GTK "选择文件"对话框**（无需 portal）→
        Ctrl+L 打开位置栏 → 粘贴 path（**微信容器内真实文件绝对路径**）→
        Enter → 真实文件发送（消息区出现"文件名 + 大小"文件卡片）。
        path 必须是微信容器内真实存在的文件；若📁未弹框（异常），回退发送
        "[文件] 文件名"文本（mode='text-fallback'）。返回 {ok, mode, note}。
        """
        import os as _os
        pid, win = self._open_chat(name)
        if not pid:
            return {'ok': False, 'reason': 'no main window'}
        # 安全护栏：聊天必须已打开，否则后续输入（Enter 发送回退文本等）
        # 可能落到其他元素（实测误触发"退出登录"弹窗）——直接返回错误。
        if not self._chat_open(pid, win, name):
            return {'ok': False, 'reason': 'chat not open: %s' % name,
                    'mode': 'chat-not-open'}
        base = _os.path.basename(str(path))
        # 点📁弹文件对话框；未弹则重试（最多3次）。不再用 text-fallback——
        # 实测 2026-12-30：聊天未就绪时发送回退文本的 Enter 误触发"退出登录"
        # 确认弹窗（危险），故直接报错由调用方处理。
        dlg = None
        for attempt in range(3):
            self.click(pid, win, *file_btn, foreground=True)
            time.sleep(3)
            dlg = self._find_dlg()
            if dlg:
                break
        if not dlg:
            return {'ok': False,
                    'reason': 'file dialog not opened after 3x 📁 click',
                    'mode': 'no-file-dialog', 'path': str(path)}
        dlg_closed = False
        try:
            self.bring_to_front(dlg['pid'], dlg['window_id'])
            time.sleep(1)
            self.press(['ctrl', 'l'], pid=dlg['pid'],
                       win=dlg['window_id'])
            time.sleep(1)
            self.paste(str(path), pid=dlg['pid'],
                       win=dlg['window_id'])
            time.sleep(1)
            self.press(['Return'], pid=dlg['pid'],
                       win=dlg['window_id'])
            # 轮询对话框关闭（Enter 确认选择 -> 发送）；未关再按一次
            for _ in range(12):
                time.sleep(.5)
                if not self._dlg_open():
                    dlg_closed = True
                    break
            if not dlg_closed:
                self.press(['Return'], pid=dlg['pid'],
                           win=dlg['window_id'])
                for _ in range(10):
                    time.sleep(.5)
                    if not self._dlg_open():
                        dlg_closed = True
                        break
        except Exception:
            pass
        if dlg_closed:
            # 关键：GTK 对话框 Enter 只把文件放入输入框附件区（待发送），
            # 必须再点右下角"发送"按钮才真正发出（实测 2026-12-30 用户发现
            # 文件一直在附件区未发送）。
            time.sleep(1)
            self._click_send(pid, win)
            time.sleep(4)
            return {'ok': True, 'mode': 'real-file', 'path': str(path)}
        return {'ok': True, 'mode': 'real-file-unverified',
                'note': 'GTK对话框未确认关闭，文件可能未发送',
                'path': str(path)}

    def read_article(self, title=None, prompt=None, out_path='/tmp/article.png',
                     with_text=True):
        """读取公众号文章：收藏"链接"分类文章 → 双击打开 → VLM 读正文。
        流程（实测）：关服务号窗（防挡）→ 主窗点"收藏" → list item
        "链接..."（可选 title 子串匹配）双击 → 文章窗（title=微信,
        pid≠主窗）→ bring_to_front → VLM describe 正文。
        with_text=False：跳过 describe（**基线用**：只测双击定位成功率，
        不依赖 VLM describe），返回 {ok, title, image_path}。
        返回 {ok, title, text}。"""
        pid, win = self._main_pidwin()
        if not pid:
            return {'ok': False, 'reason': 'no main window'}
        for w in self.list_windows():
            t = str(w.get('title', ''))
            if ('服务号' in t or '普惠' in t) and w.get('pid') != pid:
                try:
                    self.bring_to_front(w['pid'], w['window_id'])
                    time.sleep(.4)
                    self.get_window_state(w['pid'], w['window_id'],
                                          max_elements=5)
                    self.click(w['pid'], w['window_id'], 871, 20)
                    time.sleep(1.2)
                except Exception:
                    pass
        self.bring_to_front(pid, win)
        time.sleep(1)
        st, els = self.atspi_tree(pid, win, max_elements=4000)
        tok = None
        for i, r, label, cx, cy, token, line in els:
            if r == 'push button' and label == '收藏':
                tok = token
                break
        if tok:
            self.click(pid, win, element_token=tok,
                       ui_tree_revision=st.get('ui_tree_revision'))
        else:
            self.click(pid, win, 61, 229, foreground=True)
        time.sleep(2)
        st, els = self.atspi_tree(pid, win, max_elements=4000)
        tok, got_title = None, None
        for i, r, label, cx, cy, token, line in els:
            if r == 'list item' and label.startswith('链接'):
                if title is None or title in label:
                    tok = token
                    got_title = label[2:].strip()
                    break
        if not tok:
            return {'ok': False, 'reason': 'no article found in favorites'}
        self.tool('click', {'pid': pid, 'window_id': win,
                            'element_token': tok,
                            'delivery_mode': 'foreground', 'count': 2})
        time.sleep(5)
        aw = None
        for w in self.list_windows():
            if w.get('title') == '微信' and w.get('pid') != pid:
                aw = w
                break
        if not aw:
            return {'ok': False, 'reason': 'article window not open',
                    'title': got_title}
        self.bring_to_front(aw['pid'], aw['window_id'])
        time.sleep(1)
        try:
            img = self.capture()
            if img:
                open(out_path, 'wb').write(img)
        except Exception:
            pass
        if not with_text:
            return {'ok': True, 'title': got_title or title,
                    'image_path': out_path}
        desc = self.vlm('describe', prompt or
                        '这是微信公众平台的一篇文章。请给出：文章标题、'
                        '作者、正文开头（前2段）。用中文，只陈述内容。')
        return {'ok': True, 'title': got_title or title, 'text': str(desc)}

    def list_sessions(self, prompt=None):
        """列出会话（标题）。主窗左侧会话列表 **ground 读**。
        实测 2026-12-30：会话列表**不在 AT-SPI 树**（0 个 list item，自定义
        渲染）——AT-SPI 读不到；ground 39.5s 读 19 会话（标题有 OCR 微误差，
        结构对）。返回 {ok, sessions:[{title,unread}], raw}。"""
        pid, win = self._main_pidwin()
        if not pid:
            return {'ok': False, 'reason': 'no main window'}
        self.bring_to_front(pid, win)
        time.sleep(1)
        loc = self.vlm('ground', prompt or
                       '左侧会话列表：每个会话的标题（只列左侧会话列表的'
                       '标题，不含右侧聊天区，不含时间/未读数字）。返回每个'
                       '标题元素。')
        els = loc.get('elements', []) if isinstance(loc, dict) else []
        sessions = []
        for e in els:
            text = (e.get('text') or '').strip()
            x = e.get('x') or 0
            if x < 300 and len(text) > 1:
                sessions.append({'title': text, 'unread': 0,
                                 'y': e.get('y') or 0})
        sessions.sort(key=lambda s: s.get('y') or 0)
        for s in sessions:
            s.pop('y', None)
        return {'ok': True, 'sessions': sessions, 'raw': str(loc)}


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
