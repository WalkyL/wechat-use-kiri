#!/usr/bin/env python3
"""vlm-bridge: a configurable external-VLM endpoint for the cua container.

Captures the Xvnc desktop (shared /tmp, DISPLAY=:0) and asks an external
OpenAI-compatible vision-language model to describe or ground it. This is the
"external VLM" hook for the automation layer: point CUA_VLM_URL at any
OpenAI-compatible /chat/completions endpoint and call the bridge instead of
embedding a model in the container.

Configuration (environment):

    CUA_VLM_URL      OpenAI-compatible base URL, e.g. http://host:port/v1
    CUA_VLM_TOKEN    optional bearer token for the VLM endpoint
    CUA_VLM_MODEL    model name, e.g. qwen2.5-vl-7b
    CUA_VLM_PORT     listen port (default 3213)
    CUA_VLM_SIZE     capture size WxH (default 1920x1080)
    CUA_VLM_DISPLAY  X display to capture (default :0)

Endpoints (plain HTTP, same token rules as the MCP surface if CUA_ENV_TOKEN
is set and CUA_VLM_REQUIRE_TOKEN=1):

    GET  /health                 -> {"ok": true, "configured": bool}
    POST /vlm/describe           {"query": "..."} -> {"text": "...", "model": "..."}
    POST /vlm/ground             {"query": "..."} -> {"elements": [...], "raw": "..."}
    POST /vlm/locate             {"query": "...", "templates": ["<base64 png>", ...]}
                                 -> {"templates": [...], "raw": "...", "model": "..."}

The /vlm/ground prompt asks the VLM for a JSON array of visible elements with
absolute pixel boxes; the response is parsed best-effort and the raw text is
kept in "raw". The /vlm/locate endpoint is the template-input surface: it
captures the live desktop and appends each reference template (base64 PNG or
data:image URI) after it, then asks the VLM to locate every template in the
live screenshot. It returns one bbox per template:

    {"template": <0-based index>, "found": bool, "x": int, "y": int,
     "w": int, "h": int}

Coordinates are absolute pixels of the captured screenshot (origin top-left).
"""

import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.request

VLM_URL = os.environ.get("CUA_VLM_URL", "").rstrip("/")
VLM_TOKEN = os.environ.get("CUA_VLM_TOKEN", "")
VLM_MODEL = os.environ.get("CUA_VLM_MODEL", "")
VLM_PORT = int(os.environ.get("CUA_VLM_PORT", "3213"))
VLM_SIZE = os.environ.get("CUA_VLM_SIZE", "1920x1080")
VLM_DISPLAY = os.environ.get("CUA_VLM_DISPLAY", ":0")
REQUIRE_TOKEN = os.environ.get("CUA_VLM_REQUIRE_TOKEN", "") == "1"
CUA_TOKEN = os.environ.get("CUA_ENV_TOKEN", "")


def log(msg):
    sys.stderr.write("[vlm-bridge] %s\n" % msg)
    sys.stderr.flush()


def authorized(handler):
    """Check the bearer token when CUA_VLM_REQUIRE_TOKEN=1."""
    if not REQUIRE_TOKEN:
        return True
    auth = handler.headers.get("Authorization", "")
    return auth == "Bearer " + CUA_TOKEN


def capture():
    """Capture the X display as PNG bytes using ffmpeg x11grab."""
    fd, path = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    try:
        r = subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-y",
             "-f", "x11grab", "-video_size", VLM_SIZE, "-i", VLM_DISPLAY,
             "-frames:v", "1", path],
            capture_output=True, timeout=20,
        )
        if r.returncode != 0:
            err = r.stderr.decode(errors="replace")[:300]
            raise RuntimeError("capture failed: %s" % err)
        with open(path, "rb") as f:
            return f.read()
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def vlm(query, images_png, mode, anchors=""):
    """Call the external VLM; return its text answer."""
    if not VLM_URL or not VLM_MODEL:
        raise RuntimeError("CUA_VLM_URL / CUA_VLM_MODEL are not configured")
    try:
        vw, vh = (int(v) for v in VLM_SIZE.split("x", 1))
    except (ValueError, AttributeError):
        vw = vh = 0
    if mode == "ground":
        prompt = (
            "Return ONLY a JSON array of visible UI elements. Each element is "
            '{"type":"<button|input|text|icon|window|other>","text":"<text or '
            'label>","x":<int>,"y":<int>,"w":<int>,"h":<int>}. Coordinates are '
            "absolute pixels of the image, origin top-left. No prose, no code "
            "fence. Query: " + query
        )
    elif mode == "locate":
        prompt = (
            "The FIRST image is a screenshot of a desktop UI. The following "
            "images are reference templates of a target element, one per image. "
            "Locate EACH template in the screenshot. Return ONLY a JSON array, "
            "one object per template: {\"template\":<0-based index>,"
            "\"found\":true|false,\"x0\":<int>,\"y0\":<int>,\"x1\":<int>,"
            "\"y1\":<int>} where (x0,y0) is the top-left corner and "
            "(x1,y1) the bottom-right corner of the matched region. "
            "Coordinates are absolute pixels of the screenshot "
            "(%d pixels wide, %d pixels tall), origin top-left. "
            "If a template is not visible in the screenshot set "
            "\"found\":false. No prose, no code fence. " % (vw, vh)
            + ("Known layout: " + anchors + ". " if anchors else "")
            + "Query: " + query
        )
    else:
        prompt = query or "Describe this screen in detail."
    content = [{"type": "text", "text": prompt}]
    for png in images_png:
        b64 = base64.b64encode(png).decode()
        content.append({"type": "image_url",
                        "image_url": {"url": "data:image/png;base64," + b64}})
    payload = json.dumps({
        "model": VLM_MODEL,
        "messages": [{"role": "user", "content": content}],
        "temperature": 0.0,
        # LM Studio: put the answer in content (not reasoning_content) so the
        # bridge sees it directly; verified compatible with qwen3-vl-8b/fara.
        "reasoning_effort": "none",
    }).encode()
    headers = {"Content-Type": "application/json"}
    if VLM_TOKEN:
        headers["Authorization"] = "Bearer " + VLM_TOKEN
    req = urllib.request.Request(VLM_URL + "/chat/completions",
                                 data=payload, headers=headers)
    with urllib.request.urlopen(req, timeout=180) as resp:
        data = json.loads(resp.read().decode())
    msg = data["choices"][0]["message"]
    # Reasoning models (e.g. fara) put the answer in reasoning_content and
    # leave content empty under LM Studio; fall back so we don't drop it.
    return (msg.get("content") or msg.get("reasoning_content") or "").strip()


def parse_elements(text):
    """Best-effort parse of the VLM's JSON element array."""
    if not text:
        return None
    m = re.search(r"\[[\s\S]*\]", text)
    if m:
        try:
            val = json.loads(m.group(0))
            if isinstance(val, list):
                return val
        except (ValueError, TypeError):
            pass
    # fara-style fallback: one object per line (JSONL), possibly with a
    # trailing "}}" on the last line instead of a closing "]" (no array).
    out = []
    for line in text.splitlines():
        line = line.strip().strip("`").strip()
        if not line:
            continue
        try:
            o = json.loads(line)
            if isinstance(o, dict):
                out.append(o)
                continue
        except (ValueError, TypeError):
            pass
        b = re.search(r'"bbox_2d"\s*:\s*\[\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)', line)
        if b:
            out.append({"bbox_2d": [int(g) for g in b.groups()]})
    return out if out else None
    return None


def send(handler, code, obj):
    body = json.dumps(obj).encode()
    handler.send_response(code)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def handle(handler):
    if not authorized(handler):
        send(handler, 401, {"error": "unauthorized"})
        return
    path = handler.path.split("?")[0]
    if path == "/health":
        send(handler, 200, {"ok": True,
                            "configured": bool(VLM_URL and VLM_MODEL),
                            "size": VLM_SIZE})
        return
    if path == "/capture":
        try:
            img = capture()
        except Exception as e:  # noqa: BLE001
            send(handler, 502, {"error": str(e)})
            return
        send(handler, 200, {"png": base64.b64encode(img).decode(),
                            "size": VLM_SIZE})
        return
    if path in ("/vlm/describe", "/vlm/ground", "/vlm/locate"):
        try:
            n = int(handler.headers.get("Content-Length", "0"))
            req = json.loads(handler.rfile.read(n).decode() or "{}")
        except (ValueError, TypeError):
            send(handler, 400, {"error": "bad json"})
            return
        if path == "/vlm/locate":
            tpl = req.get("templates") or []
            if not isinstance(tpl, list) or not tpl:
                send(handler, 400, {"error": "templates must be a non-empty list"})
                return
            imgs = []
            for t in tpl:
                if not isinstance(t, str) or not t:
                    send(handler, 400,
                         {"error": "each template must be a base64 string"})
                    return
                if t.startswith("data:"):
                    t = t.split(",", 1)[1]
                try:
                    imgs.append(base64.b64decode(t))
                except (ValueError, TypeError):
                    send(handler, 400, {"error": "template is not valid base64"})
                    return
            mode = "locate"
        else:
            imgs = None
            mode = "ground" if path == "/vlm/ground" else "describe"
        try:
            img = capture()
            images = [img] + (imgs if imgs else [])
            anch = req.get("anchors", "")
            if isinstance(anch, list):
                anch = "; ".join(str(a) for a in anch)
            text = vlm(str(req.get("query", "")), images, mode,
                       anchors=str(anch or ""))
        except Exception as e:  # noqa: BLE001 - report any capture/VLM error
            send(handler, 502, {"error": str(e)})
            return
        if mode in ("ground", "locate"):
            elems = parse_elements(text)
            key = "templates" if mode == "locate" else "elements"
            send(handler, 200, {key: elems if elems is not None else [],
                                "raw": text, "model": VLM_MODEL})
        else:
            send(handler, 200, {"text": text, "model": VLM_MODEL})
        return
    send(handler, 404, {"error": "not found"})


def main():
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            log(fmt % args)

        def do_GET(self):
            handle(self)

        def do_POST(self):
            handle(self)

    log("listening on 0.0.0.0:%d url=%s model=%s" % (VLM_PORT, VLM_URL or "(unset)", VLM_MODEL or "(unset)"))
    HTTPServer(("0.0.0.0", VLM_PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
