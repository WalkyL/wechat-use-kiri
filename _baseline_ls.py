# -*- coding: utf-8 -*-
"""Baseline list_sessions: 3 trials of wx.list_sessions() (ground read).
Success = ok and sessions non-empty. Times each trial."""
import sys, time
sys.path.insert(0, '/home/agentdesk/wechat-use-kiri')
import wxlib
wx = wxlib.WeChat()
holder = 'lead-ls'
if not wx.lock(holder, ttl=300):
    print('LOCK FAIL'); sys.exit(1)
okc = 0
try:
    for i in range(3):
        t0 = time.time()
        try:
            r = wx.list_sessions()
            dt = round(time.time() - t0, 1)
            s = r.get('sessions', [])
            good = bool(r.get('ok')) and len(s) > 0
            if good:
                okc += 1
            print('trial %d: ok=%s n=%d dt=%ss first=%r' % (
                i, good, len(s), dt, s[0]['title'] if s else None))
        except Exception as e:
            print('trial %d EXC %r dt=%ss' % (i, repr(e),
                                              round(time.time() - t0, 1)))
finally:
    wx.unlock(holder)
print('list_sessions %d/3' % okc)
