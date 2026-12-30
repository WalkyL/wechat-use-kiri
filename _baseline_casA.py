# -*- coding: utf-8 -*-
"""Baseline case A: open_service('北京市海淀医院服务号') 3x (red-icon-scan
primary, no-Enter). close_svc matches 海淀医院/服务号 windows."""
import sys, time
sys.path.insert(0, '/home/agentdesk/wechat-use-kiri')
import wxlib
wx = wxlib.WeChat()
holder = 'lead-casA'
if not wx.lock(holder, ttl=300):
    print('LOCK FAIL'); sys.exit(1)
def close_svc():
    for w in wx.list_windows():
        t = str(w.get('title', ''))
        if '海淀医院' in t or '服务号' in t:
            try:
                wx.bring_to_front(w['pid'], w['window_id']); time.sleep(.3)
                wx.get_window_state(w['pid'], w['window_id'], max_elements=5)
                wx.click(w['pid'], w['window_id'], 871, 20); time.sleep(1)
            except Exception:
                pass
try:
    ok = 0
    for i in range(3):
        wx.cleanup_appex('close'); time.sleep(1)
        close_svc()
        try:
            w = wx.open_service('北京市海淀医院服务号')
            res = bool(w)
            print('trial %d: %s -> %s' % (i, res, (w or {}).get('title')))
            if res:
                ok += 1
        except Exception as e:
            print('trial %d err %s' % (i, str(e)[:90]))
        close_svc()
        time.sleep(3)
    print('caseA %d/3' % ok)
finally:
    wx.unlock(holder)
