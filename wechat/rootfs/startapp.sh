#!/bin/sh

# Setup ibus.
dconf write /desktop/ibus/general/preload-engines "['rime']"
dconf write /desktop/ibus/panel/custom-font "'Noto Sans CJK SC 10'"
dconf write /desktop/ibus/panel/use-custom-font true

# Launch ibus.
ibus-daemon -drx

# Launch WeChat.
# --no-sandbox: WeChatAppEx (the mini-program renderer, Chromium-based) creates
# PID/network namespaces for its sandbox. The container forbids that (EPERM:
# "Failed to move to new namespace ... Operation not permitted"), so every
# mini-program renderer crashes on start (zombie processes, no mini-program
# window). Disabling the sandbox lets mini-programs open. Chromium propagates
# --no-sandbox from the browser process to its renderers.
# See docs/container-connection.md §6.
exec /usr/bin/wechat --no-sandbox
