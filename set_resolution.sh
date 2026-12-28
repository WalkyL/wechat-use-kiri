#!/bin/bash
# 切换微信容器分辨率 (Xvfb + VLM 桥尺寸)。
# 注意: 改 Xvfb 必须重启 wechat 容器 = 重启微信 —— 登录可能需重新扫码!
# 用法: ./set_resolution.sh 1280x800     (默认 1024x768)
set -euo pipefail

SKIP=0
while [ "$#" -gt 0 ] && [ "${1#-}" != "$1" ]; do
    case "$1" in
        -y|--yes) SKIP=1; shift ;;
        *) break ;;
    esac
done
RES="${1:-1024x768}"

# 可移植: 容器内 = RESOLUTION_DIR (compose 挂载点); 宿主 = 脚本所在目录
DIR="${RESOLUTION_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)}"
PROJECT="${COMPOSE_PROJECT:-$(basename "$DIR")}"
W="${RES%x*}"; H="${RES#*x}"
if ! [[ "$W" =~ ^[0-9]+$ ]] || ! [[ "$H" =~ ^[0-9]+$ ]] || [ -z "$W" ] || [ -z "$H" ]; then
    echo "usage: $0 <WxH>  (e.g. 1280x800)"; exit 1
fi

cd "$DIR"
[ -f .env ] || { echo ".env not found"; exit 1; }

echo "!! 重启 wechat 容器以应用 Xvfb ${W}x${H}"
echo "!! 微信会重启并重连 Xvfb; 登录大概率自动恢复 (数据卷保留), 但可能需重新扫码"
if [ "$SKIP" != "1" ]; then
    echo "!! 继续请在 5 秒内 Ctrl-C 取消 ..."; sleep 5
fi

set_env() {  # set_env KEY VALUE
    local k="$1" v="$2"
    grep -q "^$k=" .env && sed -i "s|^$k=.*|$k=$v|" .env || echo "$k=$v" >> .env
}
set_env DISPLAY_WIDTH  "$W"
set_env DISPLAY_HEIGHT "$H"
set_env CUA_VLM_SIZE    "${RES}"

docker compose up -d wechat
sleep 15
docker compose up -d cua-spacesd

echo "== done: Xvfb ${W}x${H}, CUA_VLM_SIZE=${RES} =="
echo "验证:  docker compose ps wechat | grep -q Up && echo 'wechat Up'"
echo "      或 MCP list_windows 看微信窗口实际尺寸 (可能 ≠ Xvfb, 需对齐 CUA_VLM_SIZE)"
echo "!! 模板/几何常量需按 ${RES} 重新裁剪 (见 docs/container-connection.md §9.1)"
