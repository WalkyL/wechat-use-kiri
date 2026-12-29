# wechat-use-kiri 非 DSH agent 接入（Claude Code / Codex / Grok / 通用 MCP 客户端）

> 栈是 **agent 无关** 的：容器 MCP 服务器走标准 **Streamable HTTP**（`:3211/mcp`，Bearer token），
> 任何支持 MCP 的 agent（Claude Code、OpenAI Codex、xAI Grok、Cursor、Cline…）都能注册；
> VLM/分辨率/锁是独立 HTTP 端点（`curl` 即可）。DSH 只是其中一种客户端（经 `@local/wechat-use-kiri-mcp` 插件）。
> 方法学（判页、定位、锁、红线、分辨率）读本仓库 `skills/wechat-use/SKILL.md` + `docs/container-connection.md`，与 agent 无关。

## 0. 一句话

注册 MCP 服务器 `http://<HOST>:3211/mcp`（`Authorization: Bearer <CUA_ENV_TOKEN>`）→ 拿到 **70 个驱动工具**
（`list_windows` / `get_window_state` / `click` / `type_text` / `press_key` / `clipboard_write` / `scroll` / `drag` /
`verify_state` / `browser_*` / `run_steps` / `run_script` / `space_bash` …）。截图判页/VLM 定位/锁纪律/分辨率/红线
见 §4-§5。

## 1. 连接参数

| 项 | 值 |
|---|---|
| MCP 端点 | `http://<HOST>:3211/mcp`（Streamable HTTP；`/`→400、`/mcp` 无 token→401；**无 SSE**，需支持 streamable-http） |
| 认证 | `Authorization: Bearer <CUA_ENV_TOKEN>` |
| token 来源 | 宿主栈 `.env` 的 `CUA_ENV_TOKEN`（与 `:3213`/`:3214` 同值） |
| 宿主 `<HOST>` | 默认 `192.168.1.35`（内网；agent 须能路由到；可改 `.env`） |
| VLM 桥 | `http://<HOST>:3213`：`/health`、`/capture`、`/vlm/describe`、`/vlm/ground`、`/vlm/locate`（Bearer） |
| 分辨率 | `http://<HOST>:3214/resolution` GET/POST（Bearer；`{"size":"1024x1280"}`，白名单 7 个：1024x768/1280x1024/1024x1280/900x1280/1280x1280/960x1280/980x1280） |
| 锁 | `http://<HOST>:5802`：`/status` GET（**免 token**）；acquire/renew/release 同端口 |

## 2. 注册（按 agent 三选一）

### Claude Code
```sh
claude mcp add --transport http wechat-use-kiri http://192.168.1.35:3211/mcp \
  --header "Authorization: Bearer $CUA_ENV_TOKEN"
claude mcp list        # 确认 connected
```

### OpenAI Codex（`~/.codex/config.toml`）
```toml
[mcp_servers.wechat-use-kiri]
url = "http://192.168.1.35:3211/mcp"
http_headers = { Authorization = "Bearer <CUA_ENV_TOKEN>" }
```

### xAI Grok
```sh
grok mcp add --transport http wechat-use-kiri http://192.168.1.35:3211/mcp \
  --header "Authorization: Bearer $CUA_ENV_TOKEN"
grok mcp list
```

### 其他（Cursor / Cline / 通用）
任意支持 **Streamable HTTP + 静态 header** 的 MCP 客户端，填 `url` + `Authorization: Bearer <token>`。

## 3. 拿到什么（MCP 工具，70 个）

`list_apps` `list_windows` `get_window_state` `verify_state` `launch_app` `kill_app` `bring_to_front`
`set_window_frame` `invoke_menu` `click` `double_click` `right_click` `drag` `mouse_button_down/up/mouse_drag`
`parallel_mouse_drag` `type_text` `press_key` `hotkey` `set_value` `scroll` `clipboard_read` `clipboard_write`
`get_screen_size` `get_desktop_state` `get_cursor_position` `move_cursor` `set_agent_cursor_*` `get_agent_cursor_state`
`check_permissions` `health_report` `get_config` `set_config` `zoom` `page` `get_browser_state` `browser_prepare`
`browser_navigate` `browser_motion_policy` `browser_click` `browser_type` `browser_select` `browser_dialog`
`browser_set_input_files` `browser_download` `browser_pointer` `start/stop_recording` `get_recording_state`
`start_session` `get_session` `list_sessions` `end_session` `get_guide` `run_steps` `run_script`
`create/fork/list/delete/stop/start_space` `space_bash` `share/list_tcp_shares` `stop_tcp_share`。

## 4. 关键纪律（agent 无关，详见 SKILL.md）

- **锁**：一个 agent 一个任务一把锁（`:5802` 租约）；操作前 `acquire`、结束 `release`、长任务 ~500s `renew`。冲突（他人持有）等待重试，不绕过盲操作。
- **窗口**：每轮 `list_windows` 现找 `window_id`/`pid`（容器重建会换号），**禁止硬编码**。
- **CJK 输入**：`clipboard_write(text)` + `press_key('v',['ctrl'])`（CJK 必须走剪贴板）。
- **截图**：用 `:3213/capture`（ffmpeg x11grab，可靠）；**不要**依赖 MCP `get_window_state` 内置截图（跨容器 XSHM EACCES，附录 A）。
- **带前**：小程序新窗（`WeChatAppEx`）点开后被主窗盖住（openbox 不 raise 新映射窗）→ **必须** `bring_to_front(pid, window_id)` 再截图/操作（已实测）。
- **判页/定位**：`cv2.matchTemplate`（阈值 0.62）唯一精确坐标路径；VLM 单目标 + 几何锚定；**禁止批量定位**（y 等距幻觉）。
- **红线**：不杀微信、不 `wmctrl -ic`；**唯一受控重启 = §9 分辨率切换**（重启出"登录确认窗"，点"登录"自动恢复，非扫码，已实测）。
- **shm**：compose `wechat` 服务 `shm_size` 必须 ≥ **128m**（**128MB 确认可用下限**；96MB/64MB 白屏——SwiftShader 渲染进程共享内存不足崩）。改后 `docker compose up -d wechat cua-spacesd` 重建（登录恢复非扫码），`df -h /dev/shm` 验证。

## 5.1 固化功能（2026-12-29）

- **白屏根因**：容器 `/dev/shm` = docker 默认 64MB → SwiftShader Vulkan 渲染进程共享内存（命令/GPU 缓冲）分配失败 → 渲染进程崩 → 整页白屏。宿主 16G 不崩（同二进制同 flags，唯一差异 = shm）。
- **小程序搜索流程**：点侧栏小程序图标（cv2 模板 `templates/shared/wx_side_06_miniprogram_off.png`，score=1.0000）→ 新窗被盖 → `bring_to_front` → 搜索框（900×1280 (683,70)）→ `clipboard_write(名称)` + `hotkey ctrl+v`（**前台**）→ `hotkey Return` → 结果页 → 点首项卡（900×1280 (207,180)）→ 新窗（title=名称）→ `bring_to_front` → capture 确认。
- **固化功能库**：`wxlib.py`（仓库根）——`WeChat` 类：`open_miniprogram` / `search_and_open(name)` / `login_recover` / `bring_to_front` / `capture` / `is_white(png)` / `cv_locate` / `resolution(size)` / `lock(holder)`；`shm_bytes` / `crash_count`（需 host_exec）。token 走 `CUA_ENV_TOKEN`（**不硬编码**）。

## 5. 方法学（读这两个，与 agent 无关）

- `skills/wechat-use/SKILL.md`（本仓库，GitHub：`WalkyL/wechat-use-kiri`）
- `docs/container-connection.md`（§2.1 MCP 连法 / §5 点击投递 `delivery_mode` / §7 锁纪律 / §9.1 分辨率控制 / 附录 A 截图替代）
