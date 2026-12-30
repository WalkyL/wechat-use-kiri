# -*- coding: utf-8 -*-
"""Baseline read_messages: 3 trials of wx.read_messages('文件传输助手').
Success = ok and messages non-empty. Times each trial."""
import sys, time
sys.path.insert(0, '/home/agentdesk/wechat-use-kiri')
import wxlib
wx = wxlib.WeChat()
holder = 'lead-rm'
if not wx.lock(holder, ttl=300):
    print('LOCK FAIL'); sys.exit(1)
okc = 0
try:
    for i in range(3):
        t0 = time.time()
        try:
            r = wx.read_messages('文件传输助手', n=5)
            dt = round(time.time() - t0, 1)
            msgs = r.get('messages', [])
            good = bool(r.get('ok')) and bool(msgs)
            if good:
                okc += 1
            print('trial %d: ok=%s n=%d dt=%ss -> %r' % (
                i, good, len(msgs), dt, msgs[-3:]))
        except Exception as e:
            print('trial %d EXC %r dt=%ss' % (i, repr(e),
                                              round(time.time() - t0, 1)))
finally:
    wx.unlock(holder)
print('read_messages %d/3' % okc)
