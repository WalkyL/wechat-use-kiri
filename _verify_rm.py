# -*- coding: utf-8 -*-
"""Verify read_messages content accuracy: open 文件传输助手, read last 20
messages, check the expected tail (known baseline messages) in order."""
import sys, time, re
sys.path.insert(0, '/home/agentdesk/wechat-use-kiri')
import wxlib
wx = wxlib.WeChat()
holder = 'lead-vrm'
if not wx.lock(holder, ttl=300):
    print('LOCK FAIL'); sys.exit(1)
try:
    r = wx.read_messages('文件传输助手', 20)
    msgs = r.get('messages', [])
    print('ok=%s n=%d' % (r.get('ok'), len(msgs)))
    for i, m in enumerate(msgs):
        print('[%d] %r' % (i, m))
    # expected tail (known messages sent during baseline, from home2 dump)
    expected = ['测试-发送消息功能验证-12345', '测试-发送消息2-67890',
                '[文件] upload_test.txt',
                '北京大学人民医院服务号', '北京大学人民医院服务号',
                '北京普惠健康保基线-0', '基线-1', '基线-2', '北京普惠健康保']
    tail = msgs[-len(expected):]
    match = (tail == expected)
    print('TAIL_MATCH:', match)
    if not match:
        for i, (a, b) in enumerate(zip(tail, expected)):
            if a != b:
                print('  MISMATCH[%d]: got %r want %r' % (i, a, b))
        if len(tail) != len(expected):
            print('  len tail=%d expected=%d' % (len(tail), len(expected)))
    # also report any message containing 基线 (the recent-sent ones)
    print('--- contains 基线/普惠/医院 ---')
    for i, m in enumerate(msgs):
        if any(k in m for k in ('基线', '普惠', '医院', 'upload_test')):
            print('  [%d] %r' % (i, m))
finally:
    wx.unlock(holder)
