# -*- coding: utf-8 -*-
"""Baseline send_file (受限回退): 3 trials. Each sends via 📁 button (no GTK
dialog in container) -> text-fallback '[文件] 文件名'; verify the fallback
text appears in 文件传输助手 chat via read_messages."""
import sys, time
sys.path.insert(0, '/home/agentdesk/wechat-use-kiri')
import wxlib
wx = wxlib.WeChat()
holder = 'lead-sf'
if not wx.lock(holder, ttl=300):
    print('LOCK FAIL'); sys.exit(1)
okc = 0
try:
    for i in range(3):
        t0 = time.time()
        try:
            path = '/tmp/baseline_send_file_%d.txt' % i
            r = wx.send_file('文件传输助手', path)
            dt = round(time.time() - t0, 1)
            mode = r.get('mode') if isinstance(r, dict) else None
            good = bool(r.get('ok')) and mode == 'text-fallback'
            print('trial %d: ok=%s mode=%s dt=%ss' % (
                i, r.get('ok'), mode, dt))
            # verify fallback text present in chat
            try:
                rm = wx.read_messages('文件传输助手', 6)
                texts = rm.get('messages', [])
                expect = '[文件] baseline_send_file_%d.txt' % i
                if expect in texts:
                    print('  VERIFY ok: %r present' % expect)
                else:
                    print('  VERIFY FAIL: %r not in %r' % (expect, texts))
                    good = False
            except Exception as e:
                print('  VERIFY EXC %r' % repr(e)[:80])
                good = False
            if good:
                okc += 1
        except Exception as e:
            print('trial %d EXC %r dt=%ss' % (i, repr(e),
                                              round(time.time() - t0, 1)))
finally:
    wx.unlock(holder)
print('send_file %d/3' % okc)
