#!/bin/sh
# Mini-program renderer (WeChatAppEx) launch wrapper.
#
# WeChatAppEx is the Chromium-based renderer WeChat spawns for every
# mini-program. It is launched by WeChat's host library (libwmpf_host_export.so)
# with its own sandbox configuration, so the browser process's --no-sandbox does
# NOT reach it. Inside a container the namespace sandbox fails (EPERM: "Failed
# to move to new namespace ... Operation not permitted") and every renderer
# crashes on start, so no mini-program can open.
#
# The real binary is renamed to WeChatAppEx.real; this wrapper forces
# --no-sandbox onto it. v5: also --disable-3d-apis (home page stable;
# new mini-program first load may still hit the deterministic XWeb fatal). Chromium parses the switch regardless of position.
exec /opt/wechat/RadiumWMPF/runtime/WeChatAppEx.real --no-sandbox --disable-3d-apis "$@"