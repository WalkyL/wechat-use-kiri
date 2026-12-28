#!/bin/sh
cd /home/agentdesk/wechat-use-kiri
for spec in "wechat-use-wechat:0.1ns|wechat/Dockerfile.ns" "wechat-use-cua-spacesd:0.1vlm|Dockerfile" "wechat-use-lock:0.1|Dockerfile.lock" "wechat-use-webrtc:0.1min2|Dockerfile.webrtc"; do
  tag="${spec%%|*}"; df="${spec##*|}"
  echo "########## BUILD $tag (from $df) ##########"
  docker build -t "$tag" -f "$df" . || { echo "FAIL_BUILD:$tag"; exit ${#df}; }
done
echo "########## BUILD_ALL_DONE ##########"
