# -*- coding: utf-8 -*-
"""Baseline read_article (with_text=False): 3 trials of double-click open.
Success = ok (article window opened). Closes the article window between trials."""
import sys, time
sys.path.insert(0, '/home/agentdesk/wechat-use-kiri')
import wxlib
wx = wxlib.WeChat()
holder = 'lead-ra'
if not wx.lock(holder, ttl=300):
    print('LOCK FAIL'); sys.exit(1)
okc = 0
try:
    for i in range(3):
        t0 = time.time()
        try:
            r = wx.read_article(title=None, with_text=False)
            dt = round(time.time() - t0, 1)
            good = bool(r.get('ok'))
            if good:
                okc += 1
            print('trial %d: ok=%s dt=%ss -> %r' % (i, good, dt, r.get('title')))
        except Exception as e:
            print('trial %d EXC %r dt=%ss' % (i, repr(e),
                                              round(time.time() - t0, 1)))
        # close article window (title=微信, pid != main) between trials
        try:
            pid, win = wx._main_pidwin()
            for w in wx.list_windows():
                if w.get('title') == '微信' and w.get('pid') != pid:
                    wx.bring_to_front(w['pid'], w['window_id'])
                    time.sleep(0.4)
                    wx.get_window_state(w['pid'], w['window_id'],
                                        max_elements=5)
                    wx.click(w['pid'], w['window_id'], 871, 20)
                    time.sleep(1.2)
        except Exception:
            pass
finally:
    wx.unlock(holder)
print('read_article %d/3' % okc)
