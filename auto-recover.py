#!/usr/bin/env python3
"""Auto-recover WeChat mini-program: VLM detect crash/white -> refresh -> if stuck kill+reopen+refresh.
Methodology (agently: model-owned VLM detection; host-owned actions/loop).
Usage: python3 auto-recover.py [max_attempts]  (default 3)
"""
import json, subprocess, sys, time, urllib.request

TOK = "8cf7876411f7125079b7ff11e77be16622e4aa0a567c7dd7a87fa43a3a6974a5"
MCP = "http://192.168.1.35:3211/mcp"
VLM = "http://192.168.1.35:3213"
REFRESH = (65, 20)      # address-bar refresh (900x1280)
ICON = (32, 355)        # mini-program sidebar icon (main window)

def http(url, body, headers=None):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers or {}, method="POST")
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.status, dict(r.headers), r.read().decode()

def vlm_detect():
    q = '当前页面处于什么状态？只回答一个词：home（小程序主页，有"最近使用""我的常用"）、crash（崩溃页，有"喔嚯，崩溃啦"或"无法打开此网页"或"错误代码：5"）、white（整页白屏，无内容）、other（其他）。'
    try:
        st, hd, body = http(VLM + "/vlm/describe", {"query": q}, {"Authorization": "Bearer " + TOK, "Content-Type": "application/json"})
        return json.loads(body).get("text", "other").strip().lower()
    except Exception as e:
        print("  vlm err", e); return "other"

def mcp_call(tool, args, session):
    # one-shot MCP: initialize -> initialized -> tools/call (fresh session each call; ends after)
    h = {"Content-Type": "application/json", "Authorization": "Bearer " + TOK}
    st, hd, body = http(MCP, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "dsh", "version": "1.0"}}}, h)
    sid = hd.get("mcp-session-id")
    h2 = dict(h); h2["mcp-session-id"] = sid
    http(MCP, {"jsonrpc": "2.0", "method": "notifications/initialized"}, h2)
    a = dict(args); a["session"] = session
    st, hd, body = http(MCP, {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": tool, "arguments": a}}, h2)
    try:
        return json.loads(body)["result"].get("structuredContent", {})
    except Exception:
        return {"raw": body[:120]}

def list_mp_windows():
    st, hd, body = http(MCP, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "list_windows", "arguments": {"session": "ar_lw"}}},
        {"Content-Type": "application/json", "Authorization": "Bearer " + TOK})
    # list_windows may need session init; try via mcp_call
    return None

def find_mp():
    """Find WeChatAppEx window via list_windows (MCP, session-initialized)."""
    h = {"Content-Type": "application/json", "Authorization": "Bearer " + TOK}
    st, hd, body = http(MCP, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "dsh", "version": "1.0"}}}, h)
    sid = hd.get("mcp-session-id"); h2 = dict(h); h2["mcp-session-id"] = sid
    http(MCP, {"jsonrpc": "2.0", "method": "notifications/initialized"}, h2)
    st, hd, body = http(MCP, {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "list_windows", "arguments": {"session": "ar_find"}}}, h2)
    try:
        txt = json.loads(body)["result"]["content"][0]["text"]
        rows = []
        for line in txt.splitlines():
            # "WIN | pid=PID | title | WxH | onscreen="
            parts = line.split("|")
            if len(parts) >= 2 and "pid=" in parts[1]:
                rows.append((parts[0].strip(), parts[1].split("=")[1].strip()))
        return rows
    except Exception as e:
        print("  list err", e); return []

def click(pid, win, x, y, session, mode="foreground"):
    return mcp_call("click", {"pid": int(pid), "window_id": int(win), "x": x, "y": y, "delivery_mode": mode}, session)

def kill_all():
    subprocess.run(["docker", "exec", "wechat-use-kiri-wechat-1", "sh", "-c",
        "for p in $(pgrep -f WeChatAppEx.real); do kill -9 $p 2>/dev/null; done"], check=False)

def main(max_attempts=3):
    # locate mini-program window
    rows = find_mp()
    mp = [r for r in rows if "WeChatAppEx" not in r[1] or True]  # window rows from list_windows
    print("windows:", rows[:6])
    # pick WeChatAppEx (pid != 1881) window
    target = None
    for win, pid in rows:
        if pid != "1881":
            target = (pid, win); break
    if not target:
        print("no mini-program window"); return 1
    pid, win = target
    print(f"mini-program window: pid={pid} win={win}")
    for attempt in range(1, max_attempts + 1):
        st = vlm_detect()
        print(f"[{attempt}] state={st}")
        if st == "home":
            print("OK: recovered to home"); return 0
        if st in ("crash", "white"):
            print("  refresh...")
            click(pid, win, *REFRESH, f"ar_r{attempt}")
            time.sleep(6)
            st2 = vlm_detect()
            print(f"  after refresh state={st2}")
            if st2 == "home":
                print("OK: recovered to home (refresh)"); return 0
            if st2 in ("crash", "white") and attempt == 1:
                print("  stuck -> kill WeChatAppEx + reopen + refresh")
                kill_all(); time.sleep(5)
                # reopen via main window icon
                click("1881", "16777233", *ICON, "ar_reopen")
                time.sleep(6)
                click(pid, win, *REFRESH, f"ar_r{attempt}b")
                time.sleep(6)
        else:
            time.sleep(4)
    print("FAILED: could not recover to home"); return 1

if __name__ == "__main__":
    sys.exit(main(int(sys.argv[1]) if len(sys.argv) > 1 else 3))