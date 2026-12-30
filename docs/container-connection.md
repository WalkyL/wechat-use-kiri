# Kiri 容器微信 · 接入手册（给自动化 agent）

> 本文档说明：**agent 如何连接并定位 kiri 容器里的微信桌面**，替代原来"连 VM 原生微信（Xvfb `:99` + xdotool）"的通道。
> 适用模块：进京证申请、医疗报销等所有通过微信桌面（含小程序）操作的业务。

---

## 0. 一句话

**连接通道改成容器 MCP，窗口每轮用 `list_windows` 现找，坐标体系改成容器当前分辨率现定位（当前 900×1280；已验证 1024×768/1280×1024/1024×1280/900×1280）。**

```text
旧：agent → im_api(:8765/exec) → xdotool / xclip → VM Xvfb :99 上的微信（1024×768）
新：agent → MCP(:3211/mcp) → cua-spacesd 驱动 → 容器 Xvnc :0 上的微信（当前 900×1280）
```

---

## 1. 栈拓扑与端口

| 组件 | 容器 | 端口 | 用途 |
|---|---|---|---|
| 微信桌面 | `wechat-use-kiri-wechat-1` | `5800` | 浏览器 VNC 桌面（人扫码/监督/接管） |
| 自动化驱动 | `wechat-use-kiri-cua-spacesd-1` | **`3211`** | **MCP（agent 的入口）** |
| VLM 桥 | 同上 | **`3213`** | 视觉描述/元素定位 |
| WebRTC 直播 | `wechat-use-kiri-webrtc-1` | `5801` | 浏览器观看 |
| 桌面锁 | `wechat-use-kiri-wechat-lock-1` | **`5802`** | 单持有者租约 |

四个容器共享：`tmpdir` 卷（`/tmp`，含 X socket）、`pid: service:wechat`（cua-spacesd 与微信共享 PID 命名空间）。

> **不要把端口硬编码到别处**：主机是 `192.168.1.35`。

---

## 2. 连接参数

| 项 | 值 |
|---|---|
| MCP endpoint | `http://192.168.1.35:3211/mcp` |
| 协议 | MCP streamable-http（`initialize` → `notifications/initialized` → `tools/call`） |
| 鉴权 | `Authorization: Bearer $CUA_ENV_TOKEN` |
| token 来源 | 部署目录 `.env` 的 `CUA_ENV_TOKEN`（**密钥，勿硬编码、勿展示完整值**） |
| 工具加载 | MCP 工具按需加载：先 `load_tools`，再 `tools/call` |
| 锁服务 | `http://192.168.1.35:5802`（`/acquire` `/renew` `/release` `/status`） |
| VLM 桥 | `http://192.168.1.35:3213`（`/vlm/describe` `/vlm/ground` `/health`，同 token） |

DSH 侧已配好的两个插件（如果 agent 跑在 DSH 里，直接用它们即可）：

- `include:wechat-use-kiri-mcp` → 上面这个 MCP endpoint（on-demand）。
- `include:wechat-use-kiri-lock` → 锁服务 4 个工具。

---

## 2.1 MCP 连法（三种方式，任选其一）

### 方式 A：DSH 插件（agent 跑在 DSH 里，推荐）

```python
load_tools(["list_windows", "get_window_state", "click", "run_steps",
            "verify_state", "start_session", "type_text", "set_value", "get_guide"])
wins = list_windows()                     # 工具名前缀 mcp__wechat-use-kiri__
state = get_window_state(pid=..., window_id=...)
click(x=..., y=...)
```

- 插件已配好 endpoint + Bearer，token 自动带上。
- 工具**按需加载**（on-demand）：先 `load_tools` 再调用。
- 调用前**必须读** `computer-use` skill 全文（CUA 纪律：最小干扰、失败处理、隐私保护）。

### 方式 B：原生 MCP streamable-http（curl，不依赖 DSH）

```sh
BASE=http://192.168.1.35:3211/mcp
H="Authorization: Bearer $CUA_ENV_TOKEN"
CT="Content-Type: application/json"
AC="Accept: application/json, text/event-stream"

# 1) initialize（记下响应头 Mcp-Session-Id）
curl -s -D /tmp/h.txt -H "$H" -H "$CT" -H "$AC" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"agent","version":"1"}}}' \
  "$BASE" -o /tmp/init.json
SID=$(grep -i '^mcp-session-id:' /tmp/h.txt | tr -d '\r' | awk '{print $2}')
S="Mcp-Session-Id: $SID"

# 2) initialized 通知
curl -s -o /dev/null -H "$H" -H "$S" -H "$CT" -H "$AC" \
  -d '{"jsonrpc":"2.0","method":"notifications/initialized"}' "$BASE"

# 3) 调工具（**同一连接、同一 SID**）
curl -s -H "$H" -H "$S" -H "$CT" -H "$AC" \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"list_windows","arguments":{}}}' \
  "$BASE"
```

### 方式 C：Python MCP 客户端（agent 是 Python/agently）

用官方 `mcp` 客户端库连同一个 endpoint + Bearer，或直接手写 POST 如上。**关键：所有 `tools/call` 必须复用同一个 `Mcp-Session-Id`**。

> ⚠️ **单连接坑（实测）**：如果每次 `tools/call` 都新建连接（不保 `Mcp-Session-Id`），工具调用会被**会话路由**卡住（label 被 mcp_stdio 连接持有、跨调用不持久）。可靠路径是**一条长连接内** `initialize → initialized → get_window_state → click`（同一 SID）。截图/坐标都以**同一次会话**注册的 `get_window_state` 为准。

---

## 3. 定位微信窗口（**每轮都跑，禁止硬编码**）

```python
wins = list_windows()                    # 或 list_windows(app="wechat")
wx = next(w for w in wins if w["title"] == "微信")
pid, win_id = wx["pid"], wx["window_id"]
# 例: pid=1881  window_id=16777233  bounds=900x1280+0+0  app=wechat（当前分辨率）
```

**要点：**

- 驱动只看到**容器那一个 X 显示**，`list_windows` 返回的就是 kiri 微信，不会和 VM 原生微信混淆。
- **`window_id` 会变**：容器重建后会换号（实测 `16777223 → 16777233`）。**必须每轮重新 `list_windows`**。
- `pid` 在驱动视角较稳定，但同样不要写死。
- **屏幕是容器当前分辨率**（当前 `900×1280`；已验证 1024×768/1280×1024/1024×1280/900×1280）——旧脚本里所有硬编码坐标（如 `(516,534)`）在此**作废**。用 `config/layout.json` 公式 + shared 模板现定位（模板固定 36×36 不随分辨率缩放，score=1.0000，见 SKILL.md §9）。

---

## 4. 读取窗口（坐标/元素来源）

```python
state = get_window_state(pid=pid, window_id=win_id)
# -> AT-SPI 元素树 + 窗口截图（当前分辨率）
#    行 [N] 的 token = "<snapshot_id>:N"，例如 "s00000003:25"
```

- 元素树用于**语义定位**（`push button "登录"`、`list "会话"`、`list item "HackDali2025 …"`）。
- 截图用于 VLM/OCR 判页与人工核对。
- 变化检测：`get_window_state(since="latest")`。

---

## 5. 操作

```python
click(x=140, y=295)                      # 像素点击（窗口本地坐标）
click(element_token="s00000003:25")      # 语义点击（优先）
type_text("京通")                          # 文本输入
set_value(name="搜索", value="京通")        # 输入框赋值
run_steps(steps=[...])                   # 批量：点击 + 等待 + 断言
verify_state(pid, window_id, expect=[...])  # 确定性断言
```

**优先级：`element_token` 语义点击 > 坐标点击。**

**常用 MCP 工具清单**（前缀 `mcp__wechat-use-kiri__`，按需 `load_tools`）：

| 工具 | 用途 |
|---|---|
| `list_windows` | 列顶层窗口（发现微信/小程序） |
| `get_window_state` | 读 AT-SPI 树 + 截图（`since:"latest"` 变化检测、`query` 窄化） |
| `click` / `double_click` / `right_click` | 点击（element_token 或坐标） |
| `type_text` / `set_value` / `paste` | 文本输入 / 赋值 / 剪贴板粘贴 |
| `press_key` / `hotkey` / `scroll` / `drag` | 键盘 / 滚轮 / 拖拽 |
| `run_steps` | 批量动作（`wait_for`/`expect` 断言，最多 64 步） |
| `verify_state` | 确定性断言（元素存在/值/窗口边界） |
| `start_session` / `get_guide` | 会话标签 / 驱动指南 |
| `clipboard_read` / `clipboard_write` | 剪贴板（中文输入兜底） |

> 实测经验：微信自绘按钮在 AT-SPI 里只暴露 `SetFocus`，**element_token 点击可能报 `native action failed`**；此时回退到坐标点击。

### 5.1 点击投递模式 `delivery_mode`（关键）

`click` **本来就支持** `delivery_mode` 参数（`enum: ["background","foreground"]`，默认 `background`）——不需要改代码，直接传即可。

| `delivery_mode` | 行为 | 适用 |
|---|---|---|
| **`background`**（默认） | **不 raise、不激活**目标窗口；X11 走 XTEST 或独立 XInput2 虚拟指针（`mpx_pointer`）。像素点击会先试 accessible action / container selection，再落虚拟指针 | 原生控件、已聚焦控件；**最小干扰**（不抢用户焦点） |
| **`foreground`** | **显式激活目标窗口**（raise + 拿焦点）→ 在聚焦态发输入 → 完成后**尝试恢复原焦点** | Electron/Chromium、WPF/WinUI、UWP、自绘按钮等**依赖窗口聚焦态**的框架 |

**为什么 `background` 在 Electron/小程序上"点了没反应"**：Chromium 系按**窗口聚焦态**分发鼠标——窗口未被抬升/聚焦时，合成鼠标事件被吞掉或路由错。XTEST 事件在 X 协议层与真实输入无法区分，真正区别是**窗口有没有被激活**。所以 `background` 表现为无反应，`foreground` 即通。

**正常的点击长这样**（两种写法）：

```json
{ "delivery_mode": "foreground", "pid": 1886, "window_id": 16777233, "x": 516, "y": 534 }
```

```json
{ "delivery_mode": "foreground", "element_token": "s00000003:25" }
```

**坐标帧**：`x/y` 必须是**该窗口自己 `get_window_state` 截图的窗口本地像素**。桌面像素用 `scope:"desktop"` + `coordinate_frame:"desktop"`；`zoom` 像素用 `from_zoom:true`。点击前先 `get_window_state`（可带 `ui_tree_revision` 防 `stale_revision`）。

**升级规则（最小干扰 → 必要时升级）**：

1. 先 `background`（默认，不打扰用户）。
2. 不落地（Electron/Chromium、自绘按钮、未聚焦窗口）→ 改 `foreground`。代价：短暂抢焦点（Level 2），完成后尝试恢复原焦点。
3. `run_steps` 可整体设，不必每步写：

```json
{
  "pid": 1886, "window_id": 16777233,
  "delivery_mode": "foreground",
  "foreground_fallback": true,
  "steps": [
    { "tool": "click", "args": { "x": 516, "y": 534 } },
    { "tool": "click", "args": { "name": "下一步" }, "expect": [{ "text": "已提交" }] }
  ],
  "observe": {}
}
```

- 顶层 `delivery_mode` = 各步骤未自设时的默认值。
- `foreground_fallback: true` = background 被拒时自动再用 foreground 重试一次（最省事，但接受短暂抢焦点）。

---

## 6. 小程序（京通等 WeChatAppEx 子窗）

小程序是**独立子窗口**，不是主窗的一部分：

```python
# 打开小程序后，重新发现窗口
wins = list_windows()
appex = next(w for w in wins if "WeChatAppEx" in w["title"] or w["title"] != "微信")
state = get_window_state(pid=appex["pid"], window_id=appex["window_id"])
```

- 主窗（`微信`）只负责导航到小程序；**所有小程序页面操作都在子窗上做**。
- 子窗尺寸/坐标与主窗不同，同样以 `get_window_state` 为准。
- **带前必须**：小程序新窗（`WeChatAppEx`）点开后被主窗盖住（openbox 不 raise 新映射窗，点击落在主窗、聚焦留主窗；容器**有** openbox，非无 WM）→ `bring_to_front(pid, window_id)`（MCP X11 `_NET_ACTIVE_WINDOW`）再截图/操作，**已实测 900×1280**。

---

## 7. 锁纪律（Linux 微信只允许一个登录实例）

动手前拿租约，做完释放：

```sh
curl -X POST http://192.168.1.35:5802/acquire -H 'Content-Type: application/json' \
  -d '{"holder":"jjz-agent","ttl":300}'
# 成功: {"ok":true,"holder":"jjz-agent","expires_at":1798325578599}   (expires_at 为 epoch 毫秒)
# 被占: {"ok":false,...} / HTTP 423

curl -X POST http://192.168.1.35:5802/renew   -d '{"holder":"jjz-agent"}'
curl -X POST http://192.168.1.35:5802/release -d '{"holder":"jjz-agent"}'
# -> {"ok":true,"holder":null,"expires_at":null}

curl -X POST http://192.168.1.35:5802/status # 或 GET
# 空闲: {"ok":false,"holder":null,"expires_at":null}
```

- 拿到 `423` 就**等待或让出**，不要硬抢。
- `holder` 名保持一致（acquire/renew/release 必须同一个）。
- 长任务期间定时 `renew`（TTL 默认 300s）。

### 7.1 TTL 过期后还能操作吗（实测）

**技术上：能。** 锁是**咨询性（advisory）**的——`wechat-lock` 只是 HTTP 租约服务，**MCP 驱动 `cua-spacesd` 完全不检查锁**（无硬闸门）。TTL 过期后驱动照样接受点击/输入。

**但按纪律：不能继续。** 实测（acquire `ttl=2` → 等 3.2s 后）：

| 步骤 | 结果 |
|---|---|
| TTL 过期后 `status` | `ok:false`，但 **holder 仍是旧名**、`expires_at` 还是旧的（过期租约文件**残留旧名**，未清空） |
| 过期 holder `renew` | **HTTP 409**（"lease no longer yours"） |
| **别的** agent `acquire` | **`ok:true`**（过期租约已释放，**别人能接管**） |

- **`renew` 返回 409 = 铁证"租约不再属于你" → 立即停止操作**（明确停手信号，非灰色地带）。
- `status` 显示 `ok:false` 但 holder 还是你 → 说明已过期，**别被旧名骗了**，需重新 `acquire`。
- 长任务**先 renew 确认有效再操作**；操作完**必须 release**（不 release 只是挂着等过期，浪费资源、挡别人）。

---

## 8. VLM 判页/定位

```sh
# 描述当前桌面
curl -X POST http://192.168.1.35:3213/vlm/describe \
  -H "Authorization: Bearer $CUA_ENV_TOKEN" -H 'Content-Type: application/json' \
  -d '{"query":"当前是什么页面？下一步应该点哪个按钮？"}'
# -> {"text":"...","model":"qwen/qwen3-vl-8b"}

# 元素定位（返回带绝对像素框的 JSON 数组）
curl -X POST http://192.168.1.35:3213/vlm/ground -d '{"query":"找下一步按钮"}'

curl http://192.168.1.35:3213/health   # -> {"ok":true,"configured":true}
```

- 桥抓的是**同一个 Xvnc 桌面**，驱动和 VLM 看的是同一帧。
- 首次 describe 可能 30–120s，慢调用要留超时余量。

---

## 9. 自检（接入前跑一遍）

```sh
HOST=192.168.1.35
for p in 5800 5801 5802 3211 3213; do
  echo ":$p -> $(curl -s -o /dev/null -w '%{http_code}' --max-time 3 http://$HOST:$p/)"
done
curl -s -H "Authorization: Bearer $CUA_ENV_TOKEN" http://$HOST:3213/health
curl -s http://$HOST:5802/status
```

期望：`:5800=200`、`:5801=200`、`:5802=404`(根路径，`/status` 为 200)、`:3211=400`(MCP 正常)、`:3213=401`(需 token)、`/health→configured:true`、`/status→holder:null`。

---


## 9.1 分辨率控制（resolution-ctl 容器，可移植）

agent 切换微信容器分辨率走 `resolution-ctl` 容器（`compose.yaml` 的 `resolution-ctl` 服务，宿主端口 **3214**）。它是栈内镜像（`wechat-resolution-ctl:v1`，基镜像用栈内已有的 `wechat-use-cua-spacesd`，不依赖外网基镜像），**不依赖宿主 systemd、docker CLI 或 compose 插件**——通过挂载宿主 `docker.sock` 的 Docker Engine API（仅标准库）重建 `wechat` + `cua-spacesd` 使新 env 生效。**任何 Docker 主机 `docker compose up -d` 即起**，无需宿主装任何东西（宿主 docker socket 路径用 `.env` 的 `DOCKER_SOCK` 参数化，默认 `/var/run/docker.sock`）。

```sh
TOKEN=$CUA_ENV_TOKEN
# 查当前/切换
curl -s -H "Authorization: Bearer $TOKEN" http://$HOST:3214/resolution
curl -s -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
     -d '{"size":"1024x1280"}' http://$HOST:3214/resolution
# -> {"ok":true,"size":"1024x1280","note":"微信已重启; 若出现登录确认窗需点一次'登录'恢复"}
```

- 允许值：`1024x768`、`1280x1024`、`1024x1280`、`900x1280`、`1280x1280`、`960x1280`、`980x1280`（`resolution_ctl.py` `ALLOWED` 7 个）。
- **换分辨率 = 重启 wechat 容器 = 重启微信**：Xvfb/Xvnc 尺寸启动时锁死，只能重建生效。微信数据卷保留，**不会丢登录**：重启后弹"登录确认窗"，agent 点一次绿"登录"即恢复（非扫码，已实测 768→1280→768 往返闭环）。
- 宿主脚本 `./set_resolution.sh 1280x800` 等价（改 `.env` 的 `DISPLAY_WIDTH/HEIGHT` + `CUA_VLM_SIZE`，重启 wechat + cua-spacesd；路径可移植，容器内用 `RESOLUTION_DIR`，宿主用脚本所在目录）。
- 切分辨率后**布局常量按新尺寸**（`config/layout_<res>.json`；图标模板 36px 一套共享、跨分辨率通用，无需重新裁剪）。**cua-driver click 坐标是 get_window_state 截图帧**——>1.15MP 被缩放（1280×1280 frame_scale=0.8375），CV2 /capture 给的是全帧坐标，须乘 frame_scale 再 click（wxlib.click 已自动处理；裸 MCP click 需自己换算）。

## 9.2 白屏根因 + shm 修复 + 小程序搜索（固化，2026-12-29）

**白屏根因**：容器 `/dev/shm` = docker 默认 **64MB** → SwiftShader Vulkan 渲染进程共享内存（命令/GPU 缓冲）分配失败 → 渲染进程崩 → 整页白屏。宿主 `/dev/shm`=16G → 不崩（同二进制、同 GPU flags，唯一显著差异 = shm）。

**修复**：compose `wechat` 服务 `shm_size: 128m`（**128MB 是确认可用下限**——实测 512/192/128MB 京通均加载；**96MB 与 64MB 必白屏**（96M 白屏 + 新 dmp））。改后 `docker compose up -d wechat cua-spacesd` 重建（登录确认窗点"登录"恢复，非扫码）；验证 `docker exec wechat-use-kiri-wechat-1 df -h /dev/shm`（应 128M）。

**打开小程序（固化，AT-SPI 优先）**：`wxlib.open_app(name, popup=...)`（= `search_and_open` 别名）——① 点侧栏"小程序面板"（wechat 主窗树 `[11] push button "小程序面板"`，900×1280 中心 (61,373)；cv2 兜底模板 `templates/shared/wx_side_06_miniprogram_off.png`；面板已开则直接带前不 toggle）→ ② 面板树 `entry "搜索"`（900×1280 (883,81)）→ `clipboard_write(名称)` + `hotkey ctrl+v`（前台）+ `hotkey Return` → ③ 结果树 **`role='section'` 精确匹配**（先精确 label==name 再子串，防误配文档标题"京通_搜索"）→ ④ 新窗（title=名称，`app=WeChatAppEx`）→ `find_window(title, app)`（**AND 逻辑**：title+app 都匹配才返回；原 OR 会误返回面板）→ `bring_to_front` → ⑤ `popup` 弹窗点掉（str=AT-SPI label；`(x,y)`=坐标兜底，**京通"我知道了"不在 AT-SPI 树 → popup=(500,1161)**）→ capture 确认。实测 2026-12-29 京通，30s 内返回目标窗。**AT-SPI 读不到的元素**（京通"我知道了"弹窗按钮、京通内搜索"进京证办理"服务卡 AT-SPI 坐标 (759,171) 偏移、实际 (200,300)）→ **坐标兜底**。

**京通内搜索（进京证申请，固化）**：京通主页"搜索服务、事项"框（`config/layout_900x1280.json` `jt_search.search_box` (564,282)；AT-SPI `[271] section "￼搜索服务、事项"`）→ 键入"进京证"+回车 → 办事服务"进京证办理" → 点卡（`jt_search.result_first` (200,300)，坐标兜底）→ **进京证申请页**（鲁MD***7、剩余次数、生效/有效期、**申请办证**按钮；本服务由北京市公安局交通管理局提供）。

**固化功能库**：`wxlib.py`（仓库根，agent 无关，token 走 `CUA_ENV_TOKEN`）——`WeChat` 类封装 `open_miniprogram` / `open_app`（= `search_and_open` 别名，AT-SPI 全流程 + popup）/ **`open_service(name, menu=None, ...)`**（服务号（公众号）聊天窗：搜索**分步独立调用**（`atspi_click(['搜索'])` → 坐标兜底 (283,68) → `ctrl+a` → **CJK 剪贴板+Ctrl+V** → 回车；**不能用 run_steps 单批**——搜索下拉瞬态弹窗会抢占焦点，批内输入丢失（实测 0 字））→ **回车直开精确匹配聊天窗**（`find_window(title=name, app='wechat')` 直接命中，**无需点结果**；名称必须**带"市"**，`北京市海淀医院服务号`/`北京市海淀医院` 实测即开窗，字面 `北京海淀医院`（无市）不匹配返回 None）→ 精确名不中（多结果，实测 '北京普惠健康保'：下拉含 5 条搜索建议 + 服务号 + 小程序，回车开"北京普惠健康保 - 搜一搜"新窗不直开聊天窗）→ **重开搜索下拉再点"服务号"区精确名行 `svc_row (145,343)`**（`config svc_search.svc_row`，900×1280，依赖下拉中"搜索"区结果数，仅供兜底；atspi 能读到下拉行则优先；勿点 (301,737)——多结果会误点通讯录联系人） → 带前 → 底部菜单**坐标点击** `service_menu(pid, win, labels)`——`config service_menu`（医院信息 (283,1269)/就医服务 (560,1269)/个人中心 (833,1269)@900×1280）+ **语义槽位几何兜底**（槽0=医院信息/医院概况，槽1=就医服务/就医指南，槽2=个人中心/便民服务；x=[283,560,833]，y=1269，跨账号通用）；**服务号底部菜单是自定义绘制，AT-SPI `push button` 点不动（实测"就医服务"无效），坐标点击才弹子菜单**（实测"就医服务"→医学知识/电子票据/就诊人管理/我的订单/个人中心 5 项；"医院概况"→微官网/医院介绍/医院新闻/医院交通/宣传矩阵 5 项）；`labels` 均不识别返回 None 不误点。实测 2026-12-29 北京大学人民医院服务号 16s + 2026-12-30 北京市海淀医院服务号/北京市海淀医院）/ `cleanup_appex`（**决策**：日常 `mode='close'` 点 ✕ 关窗（默认 (883,32)@900×1280，frame_scale 自动换算），关后仍 >`kill_threshold`（默认 0）个 WeChatAppEx 进程且给了 `host_exec` → 自动 `mode='kill'` 兜底 `docker exec pkill -9 -f WeChatAppEx.real`；白屏/卡死直接 `mode='kill'`。返回 `{before,after,mode,closed,killed}`。**事实**：`close` 窗进程退但主/子进程留（2 窗→15→11）；`kill` 杀掉后 **wechat 主进程自动重启 WeChatAppEx**（after≈10，清不干净）——都是**释放窗口/缓解**，wechat 主进程 + 登录始终保留；全清只能停 `wechat` 容器（丢登录，红线））/ `login_recover` / `bring_to_front` / `capture` / `describe` / `vlm` / `is_white` / `cv_locate` / `resolution` / `lock` / `click`（element_token 或 x/y + frame_scale 换算）/ `paste` / `press` / `find_window`（AND：title+app）/ `atspi_tree` / `atspi_click`（两遍匹配 + role）；`shm_bytes` / `crash_count`（需 host_exec）。方法学见 SKILL.md。**AT-SPI 可用性**：compose `cua-spacesd` 加 `AT_SPI_BUS_ADDRESS: unix:path=/tmp/run/user/app/at-spi/bus_0` 后 `get_window_state` 能读 wechat + WeChatAppEx 完整子树（`degraded=None`；`tree_format='both'` 拿 element_token + 坐标；`since` diff）。

## 9.3 门诊病历卡片抓取（容器通道版，实测 2026-12-29）

**流程**：微信主窗 → 小程序面板 → 搜/点"北京市海淀医院"（`app=WeChatAppEx` title 含"海淀医院"）→ 首页滚动到"门诊服务" → 点"门诊病历" → 卡片列表抓取。

**决定性结论（vs 旧 VM 通道）**：

1. **小程序内容页（门诊病历卡片）AT-SPI 树读不到语义**——卡片字段（科室/医生/日期）**不在** `get_window_state` 树里（仅外框：`entry "搜索"`/`section "就诊人"` 等）。**数据必须截图 + VLM**（与旧 VM 通道一致）。但**外层导航/入口**（"门诊病历"按钮、"搜索医生或科室"）**在树里**，可用 `element_token` 点击——比旧通道强。
2. **门诊病历入口**：首页滚动（`scroll direction='down' by='page'`，**必须 `delivery_mode='foreground'`**，否则 Electron 丢后台滚动）→ 树 `section "门诊病历"`（900×1280 `@(136,627) 210x49`，中心 (241,651)）→ `element_token` 点击。
3. **蓝钮几何（900×1280 标定）**："查看详情"蓝钮 **x=652-837**（旧 1024×768 是 299-376，**作废**），蓝钮高 72，相邻卡蓝钮顶间距 **347**（旧 CARD_H=149 作废）。
4. **抓取器 `read_mr_cards_ct.py`**（仓库根，替代旧 `read_mr_cards.py` VM 版）：每帧 `wx.capture()`（桥 /capture，900×1280）→ CV2 蓝钮段检测（x652-837，段高≥40 且贴左才是真钮，排除顶部蓝条）→ `C.vlm_describe` 整页读卡（JSON 数组 dept/doctor/date）→ 去重键 `(dept,doctor,date)` → `scroll` 前台下滚 → 循环；**全程 `wx.lock('lead', ttl=600)` 封包**（每帧 `renew`），入库 `medical_records.db`（**先 SELECT 查重再 INSERT**——表无 UNIQUE 约束，`INSERT OR IGNORE` 会重复）。
5. **入库字段**：`medical_records.db` 表**无 `doctor` 列**（旧建表只到 `detail_count`）→ 抓取器自动 `ALTER TABLE ADD COLUMN doctor TEXT`（已执行）。patient=`*瀚升`、hospital=`北京市海淀医院`。
6. **VLM 文本可靠、坐标不可靠**：`describe` 读卡 dept/doctor/date 正确；但 VLM 返回的 `y_top/y_btn` 是**它自己的缩放坐标**（非 CV2 帧），**只用于文本，坐标以 CV2 蓝钮检测为准**。
7. **实测结果**：12 帧抓 **23 张**门诊病历卡（2026-11-17 → 2026-04-10，科室/医生/日期全部有效），去重正确（重叠卡不重复），入库正常。数据与旧 VM 流程抓的卡一致（心血管内科/宋丽萍/2026-11-17 等）。
8. **scroll 前置**：MCP `scroll` 报 `screenshot_context_missing` → **滚动前先 `get_window_state`**（同 session 绑定截图上下文）再 scroll。

**门诊病历页卡片样例**（900×1280 实测）：

```text
科室：心血管内科门诊    医生：宋丽萍    2026-11-17    [查看详情]
科室：皮肤科门诊        医生：李真      2026-10-29    [查看详情]
科室：消化内科门诊      医生：杨寄华    2026-10-29    [查看详情]
...（23 张，滚到 2026-04-10）
```

## 10. 旧 → 新 差异对照

| 项 | 旧（VM 原生） | 新（kiri 容器） |
|---|---|---|
| 通道 | im_api `:8765/exec` + xdotool/xclip | MCP `:3211/mcp` + 驱动 |
| 显示 | Xvfb `:99` | 容器 Xvnc `:0` |
| 分辨率 | **1024×768** | **容器当前（900×1280，已验证多档）** |
| 窗口 id | 硬编码（如主窗 4194321） | **每轮 `list_windows` 现找** |
| 定位 | 硬编码坐标 | VLM / AT-SPI 现定位 |
| 截图 | `cua_shot.sh` | `get_window_state` 返回 |
| 锁 | 无 | `:5802` 租约（必做） |
| 中文输入 | xclip + ctrl+v | `set_value` / `type_text` / 剪贴板 |

**分辨率换算（仅参考）**：不同分辨率不严格等比，**建议 VLM/AT-SPI 重新定位而非缩放**；模板固定 36×36 像素不随分辨率缩放（`templates/shared/`，score=1.0000）。

---

## 11. 常见坑

1. **`window_id` 过期** → 容器重建/重启微信后变号；每轮重新 `list_windows`。
2. **`native action failed`** → 自绘控件只暴露 `SetFocus`，改用坐标点击。
3. **`stale_revision` / `Window target ... is stale`** → 窗口变了，重新 `list_windows` + `get_window_state`。
4. **坐标错位** → 用了旧分辨率的坐标；本容器是当前分辨率（900×1280），**VLM/几何重新定位**。
5. **`423` 锁被占** → 另一个 agent 持有；等待或释放后重试。
6. **微信停在登录页**（280×380）→ 容器重建后需点一次「登录」（必要时手机确认），窗口会变大成当前分辨率主界面。
7. **慢调用断连**（VLM describe、docker 命令）→ 加超时余量，必要时后台执行 + 轮询日志。
8. **登录态**在 `wechat-use-kiri/wechat/.xwechat` + `wechat/xwechat_files`（bind-mount）——**备份这两个目录**即可在容器重建后恢复。
9. **`background` 点击无反应**（Electron/小程序/自绘按钮）→ 改 `delivery_mode:"foreground"`（激活窗口再点，见 §5.1）。