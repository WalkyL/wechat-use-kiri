---
name: wechat-use
description: 操作微信（PC 版 + 小程序）的自动化方法论 —— 容器通道（MCP :3211 + VLM 桥 :3213 + Lock :5802）、截图/点击/输入、VLM 读图、判页/定位、安全红线。使用微信小程序（如北京海淀医院、北京普惠健康保、京通/进京证）抓取/上传前必须完整阅读本 skill；任何 cua 操作微信前都要遵守。
whenToUse: 任务涉及操作微信（微信 PC 客户端、微信小程序、WeChatAppEx 容器、公众号会话、小程序内抓取/上传/导航），或引用本项目微信自动化脚本时。
---

# 微信自动化使用规范（wechat-use，容器通道）

> 适用范围：微信 PC 客户端（Electron）+ 微信小程序（`WeChatAppEx` 容器）的
> 截图、点击、输入、VLM 读图、判页、定位、导航。**操作微信前必须先读本 skill。**
>
> 环境：远程 Linux 主机 `192.168.1.35`；微信跑 `wechat` 容器 Xvfb `:0`，当前 **900×1280**（已验证 1024×768 / 1280×1024 / 1024×1280 / 900×1280）；
> GUI 经 MCP `:3211/mcp`；VLM 经 HTTP 桥 `:3213`；单持有者租约 Lock `:5802`。
> 详细参数/接入步骤见 **`docs/container-connection.md`**（仓库 `WalkyL/wechat-use-kiri`）。
> **非 DSH agent（Claude Code / Codex / Grok / 通用 MCP 客户端）接入**见 **`docs/mcp-clients.md`**——栈是 agent 无关的（注册 `:3211/mcp` 即可，方法学同本 skill）。

## 0. 关键前提（为什么只能截图+VLM）

微信小程序是 `WeChatAppEx` 容器（`/opt/wechat/RadiumWMPF/runtime/WeChatAppEx`），**不是浏览器**：

- **cua-driver 的 AT-SPI 树可用**：compose `cua-spacesd` 加 `AT_SPI_BUS_ADDRESS: unix:path=/tmp/run/user/app/at-spi/bus_0` 后，`get_window_state` 能读 wechat 主窗 + WeChatAppEx 小程序**完整子树**（`degraded=None`；`tree_format='both'` 拿 element_token + 坐标；`since` 做 diff）。**点击优先 `element_token`**（`wxlib.atspi_click`，两遍匹配：先精确 label==name 再子串，可加 `role` 过滤，防误配如"京通_搜索"标题）。
- **无 CDP 端口**：微信主进程无 `--remote-debugging-port`，`browser_*` 无法 attach。
- **结论**：读内容 **AT-SPI 树优先**（label/role/坐标），**判页/兜底** 用 截图 + VLM 读图；点击可靠通道 = **MCP `click`**（`element_token` 或窗口像素坐标）。**AT-SPI 读不到的元素**（如京通"我知道了"弹窗按钮不在树、需坐标 (500,1161)；京通内搜索"进京证办理"服务卡 AT-SPI 坐标 (759,171) 偏移、实际 (200,300)）→ **坐标兜底**。

## 1. 通道（动作层，容器）

| 用途 | 通道 | 说明 |
|---|---|---|
| 截图 | VLM 桥 `GET /capture`（Bearer） | ffmpeg x11grab 抓 `:0`，**可靠 1024×768**（MCP get_window_state 截图受限，见附录 A） |
| 点击 | MCP `click`（`x/y` 窗口本地像素 / `element_token`） | 坐标以窗口截图左上原点为准 |
| 中文输入 | MCP `clipboard_write(text)` + `hotkey {"keys":["ctrl","v"],"delivery_mode":"foreground"}` | **CJK 必须走剪贴板**；MCP **有** `hotkey` 工具（**必须前台**——Chromium/Electron 丢弃后台键盘事件，实测） |
| 键盘 | MCP `press_key`（`key` + `modifiers`） | Return / Down / ctrl+v 等 |
| 窗口 | MCP `list_windows`（每轮现找，禁止硬编码） | 容器重建会换 window_id |
| 滚轮 | MCP `scroll`（`x,y,deltaLinesX,deltaLinesY`） | 正数显示上方/左侧 |
| VLM | HTTP 桥 `:3213` `/vlm/describe` `/vlm/ground` `/vlm/locate` | 独立 HTTP（**不经 MCP**），Bearer token |

- **CJK 红线**：一切中文文本（搜索词、姓名、科室、地址）必须 `clipboard_write(text)` → `press_key('v',['ctrl'])`。
- **窗口纪律**：每轮 `list_windows({app:'wechat'})` 现找 `window_id`/`pid`；点击前**同帧截图**（`get_window_state`）再 `click`。

### 1.1 锁封包（必须，防 agent 互相打断）

容器只有**一个桌面**（微信窗口 + 小程序都在 Xvfb `:0` 1024×768）。**任何微信操作必须在锁内（封包）**——否则两个 agent（如「进京证」+「海淀医院」）并发就是同一个桌面，互相打断、全乱。

- **一个 agent、一个任务 = 一把锁**：`wechat_lock_acquire(holder="<agent名>", ttl=600)`（**默认 TTL 600s = 10 分钟**）→ 整个操作序列 → `wechat_lock_release(holder)`；**不要每步单独拿/放锁**（中途释放会漏进另一个 agent）。
- **长任务续锁**：锁内每 ~500s `wechat_lock_renew(holder)`（同一 holder）；不续则 TTL 到期自动释放。
- **冲突**：acquire 返回 `ok:false`（他人持有）→ 等待重试，**不绕过锁盲操作**；你的租约丢（409）→ 立即停止操作。
- 代码版：`cua_conn.py::Lock(holder, ttl=600).held()`（`with` 自动 acquire→release，冲突按 5s 重试）。

## 2. 截图通道（容器）

- **主通道 = 桥 `GET /capture`**：`curl -H "Authorization: Bearer $CUA_ENV_TOKEN" http://192.168.1.35:3213/capture` → `{png:base64, size:"1024x768"}`（ffmpeg x11grab 抓 `:0`，可靠）。**判页/定位用这张图**。
- MCP `get_window_state` 的 **AT-SPI 树可用**（`query`/`since`），但**内置截图在容器重启后 `Permission denied (os error 13)`**（附录 A，cua-driver XSHM 跨容器）——**不要依赖**。
- `click` 的 x/y 基于 `/capture` 的 1024×768 像素（微信窗口全屏，窗口像素 = 桌面像素）。

## 3. VLM 读图（读字段 + 判页）

- 桥：`http://192.168.1.35:3213`；模型 `qwen/qwen3-vl-8b`（主机 `.env` 的 `CUA_VLM_MODEL`；LM Studio `http://192.168.1.24:1234/v1`）。
- 端点：`/vlm/describe {query}` → `{text,model}`；`/vlm/ground {query}` → `{elements,raw,model}`；`/vlm/locate {query, templates:[b64], anchors?}` → `{templates:[{template,found,x0,y0,x1,y1}],raw,model}`。
- **定位精度结论（实测，写 agent 前必读）**：
  - **`cv2.matchTemplate`（阈值 0.62）= 坐标定位唯一精确路径**：微信左边栏 8 图标 8/8，score 0.997–1.000，偏差 (0,0)。
  - VLM 单目标 + 几何锚定 + 角点格式：x 准（±8），y 偏 **+18**（可校准）。
  - **多模板批量 → y 等距幻觉**（72px / 55-64px 步长）——**禁止批量定位**。
  - fara 语义识别强（找到控件）但 y 偏 +34；**坐标点击不用 fara**。
- **fara 输出坑**：LM Studio 把答案放 `reasoning_content`；桥已发 `reasoning_effort:"none"` 让答案进 `content`，并 fallback 读 `reasoning_content` + 容错 JSONL（`}}]` 尾巴）。
- **坐标格式**：用**角点 `x0/y0/x1/y1`**（`w/h` 会被模型当成图标间距）。
- **锚定 prompt 要点**：给几何（"列的 x 约 32，图标高约 36，垂直间距约 48，最上一个中心 y 约 121"），单目标定位；**多模板不加锚定 = 幻觉**。

## 4. 判页（"什么情况才是进入正确的页面"）

- 确定性判定 = 正锚点 `pos` 命中 ≥ `min_hit` 且 负锚点 `neg` 均不命中 且（可选）几何校验 `geo`。
- 几何 `geo=True`：要求是 mp 面板窗（几何固定不依赖窗名）；弹窗设 `geo=False`。
- VLM 只提供锚点子串，**不做"是不是该页"的模糊判断**——正/负锚点 + 几何全部由 host 确定性判定。
- 示例：`login = {pos:["手机号验证登录","获取验证码"], neg:["被保险人"], min_hit:1, geo:True}`。

## 5. 小程序页面结构速查

- 页面分区（海淀医院首页）：**门诊服务 → 住院服务 → 便民服务**。门诊服务 8 入口：门诊缴费、门诊发票、检查预约、线上报到、门诊病历、药品处方、就诊排队、报告查询。
- 就诊记录页：标题"就诊记录"，有"挂号记录/预约记录"页签，卡片含"就诊科室/建议时间/医事服务费/就诊"。
- 上传影像资料页栏顺序（普惠健康保）：证件 → 银行账户 → 住院票据及清单（*就诊病历 / *医疗费用票据原件 / *医保结算费用清单 / *医疗费用明细清单 / 检查及检验报告 / 第三方费用补偿原始凭证）→ 其他材料；底部固定"暂存 / 提交材料"。
- 上传类目**硬上限 30 张**：栏满 30 张后相机框**自动消失**；未满时相机框在下一空位。单次批量上限 9 张 → 30 张需 9/9/9/3。

## 6. 导航与滚动（容器）

- 列表页滚动：`scroll(x, y, deltaLinesX=0, deltaLinesY=3)`（下滚）。**每步截屏确认，禁止盲点**。
- 卡片定位：**cv2 模板匹配**（阈值 0.62，去重半径 40px，排序 `(y//40, x)`）；或蓝钮像素检测（`b>170 & r<90 & 90<g<180`）行投影找按钮段。
- 点击卡片"查看详情"：按钮中心。**点击前必须截图确认按钮可见**。

### 6.1 小程序崩溃恢复（"无法打开此网页 错误代码 5"）

**现象**：小程序 webview 整页显示"无法打开此网页 / 请尝试按以下提示操作：重新启动微信 / 错误代码：5"，有"重新加载"蓝色按钮（页面自身建议重启微信）。

**根因（实测，5 个 dmp 解析）**：崩溃 = **确定性 Chromium 致命**，5/5 dmp RIP 完全相同：offset `0x9e53be8`，落在 `WeChatAppEx.real`（Chromium 本体），异常码 `0x5`(SIGTRAP)；崩溃点 `int3`(0xCC)@`0x9e53be7` + `ud2`(0x0F 0x0B)@`0x9e53be8`，前一条 `call malloc_stats`（glibc 堆统计）→ **CHECK/assert 致命**（WeChatAppEx/XWeb 自身 bug，非 SwiftShader 库崩、非 OOM、非网络）。**GPU 配置实测都不能完全防崩**：基线 SwiftShader 秒崩；强制 Mesa llvmpipe（`--use-angle=gl`）仍崩（同址）→ 证伪"SwiftShader 崩"；`--disable-webgl` 仍崩（同址）；`--disable-3d-apis` **主页稳定 ~5min（部分改善）**，但**新小程序首载（京通首次打开）仍可能崩**（同址）。→ 与 GPU 后端/WebGL/3D-APIs 无关，是 **WeChat/XWeb 确定性致命**；`--disable-3d-apis` 值得保留（主页不再秒崩），真正缓解 = 下方"重新加载"SOP。wrapper 已带 `--disable-3d-apis`（`wechat/rootfs/appex-wrapper.sh`，`wechat/Dockerfile.ns` 打包）。

**关联症状（同一根因，勿当网络故障）**：小程序主页/列表页**部分图标或封面灰色占位**（其余正常）。判定非网络：DNS 正常（CDN 域名解析成功）、主机/容器可达微信 CDN、多数图能加载、点 ⟳ 重载能恢复一部分且新内容在拉、**同一图标有时成有时灰**（排除单主机不通）。实质 = **渲染器崩溃中断了图片加载/解码**（在途请求被丢）。处理：点工具条 ⟳ 重载（或按下方 SOP）恢复；**不必查网**。

**恢复 SOP（不重启微信，符合 §7 红线）**：
1. **锁内**：`list_windows` 找 `app=WeChatAppEx` 窗口（全屏，取当前分辨率）拿 `pid`/`window_id`（每轮现找）。
2. **同一 session 标签**：先 `get_window_state(pid, window_id, session:"recover")`（给坐标点击建截图绑定——否则 click 报 "No screenshot of window in this session"），再 `click(pid, window_id, x, y, session:"recover", delivery_mode:"foreground")`。
3. **坐标（关键：用地址栏 ⟳，勿用崩溃页"重新加载"钮）**：地址栏刷新 ⟳ 在 `/capture` 上 **900×1280 → (65,20)**（顶栏左侧，浏览器刷新，非崩溃页按钮）；其他分辨率按比例（宽约 7%、高约 1.5%）。或用 VLM `/vlm/locate` 找"刷新"。**实测（2026-12-29）：崩溃页"重新加载"钮 (707,568) 会循环崩溃**（错误 5 复发，crashpad 又 +1），**勿用**；地址栏 ⟳ 才可靠恢复主页。
4. **确认（必须）**：点击后**重新 capture**（`/capture`）——恢复后回到**小程序主页**（最近使用/我的常用），崩溃页消失。**点击后必须确认，勿盲点**（unconfirmed 会 double-fire）。
5. **重开目标小程序**：恢复的是启动器主页，具体小程序需重新点开（最近使用/我的常用里的图标）。
6. **若地址栏 ⟳ 无效**（浏览器卡死/白屏、⟳ 点了无反应）：**杀 WeChatAppEx 进程**（`pkill -9 -f WeChatAppEx.real`，保留 wechat 主进程；宿主会自动重拉新浏览器）→ 点小程序侧栏图标（900×1280 → (32,355)）重开 → 崩溃页出现后按步骤 3 点地址栏 ⟳ → 主页。重复一次；仍无效才考虑 §9 受控重启（分辨率切换，登录自动恢复）——**不要 `docker restart` / 杀微信进程**。

**白屏（小程序自身，非崩溃页）**：点开具体小程序（如京通）后整页白屏、仅顶栏可见（标题栏 ... − ⟳ ⊙，内容全白）= **同一确定性 Chromium 致命**（渲染进程崩，同址 `0x9e53be8`）。处理同上：先地址栏 ⟳ (65,20) 恢复主页；若 ⟳ 循环/白屏不消，按步骤 6 杀 WeChatAppEx 重开。

**白屏真正根因（2026-12-29 修正，覆盖上文"确定性 Chromium 致命"结论）**：容器 `/dev/shm` 太小（docker 默认 **64MB**）→ SwiftShader Vulkan 渲染进程共享内存（命令/GPU 缓冲）分配失败 → 渲染进程崩 → 整页白屏。宿主 `/dev/shm`=16G → 不崩（同二进制、同 GPU flags，唯一显著差异 = shm）。**修复**：compose `wechat` 服务加 **`shm_size: 128m`**（`/dev/shm` **128MB 是确认可用下限**——实测 512MB/192MB/128MB 下京通均正常加载（重要提示弹窗+内容，**不再白屏**，无新 dmp）；**96MB 与 64MB 必白屏**（96M 下白屏 + 新 dmp，渲染进程崩））。

**shm 梯度（实测，2026-12-29 京通 900×1280）**：64MB→白屏；96MB→**白屏 + 新 dmp**；**128MB→加载（确认可用下限）**；192MB/512MB→加载。**小程序窗被主窗盖住（必须带前）**：点小程序图标后 `WeChatAppEx` 新窗**初始 z=0 在主窗后面**（openbox 不 raise 新映射窗；点击落在主窗、聚焦留主窗）→ **`bring_to_front` 必须**（MCP X11 `_NET_ACTIVE_WINDOW`，已实测 900×1280）。容器**有** openbox（WM），非无 WM。

**注意**：改 compose 后需 `docker compose up -d wechat cua-spacesd` 重建（会重启 wechat → 登录确认窗点"登录"恢复，非扫码）；重建后 `docker exec wechat-use-kiri-wechat-1 df -h /dev/shm` 验证（应为 **128M**）。若再白屏 → 先按上方 ⟳ / 杀 WeChatAppEx SOP，仍不行才考虑调大 shm（2g）。

**打开小程序（点侧栏"小程序面板" → 进面板页 → 搜索 → 点结果 → 带前）——用 `wxlib.open_app`（AT-SPI 优先，cv2/几何兜底；实测 2026-12-29 京通，30s 内返回目标窗）**：
1. **入口**：wechat 主窗树 `[11] push button "小程序面板"`（900×1280 中心 (61,373)）→ `atspi_click`（element_token）；面板已开则直接带前（不 toggle 关掉）。cv2 兜底：`MP_ICON_TEMPLATE`（`templates/shared/wx_side_06_miniprogram_off.png`）定位侧栏图标。
2. **搜索框**：面板树 `entry "搜索"`（900×1280 (883,81)）→ `atspi_click`（entry）→ **键入名称+回车**（CJK 剪贴板+ctrl+v，**勿点"使用过"历史**，能搜到未用过）。
3. **点结果**：结果树 **`role='section'` 精确匹配**（先精确 label==name 再子串，防误配文档标题"京通_搜索"）→ 目标小程序新窗开（`app=WeChatAppEx`，title=名称）。
4. **带前**：`find_window(title, app)`（**AND 逻辑**：title+app 都匹配才返回；原 OR 会误返回面板）→ `bring_to_front(pid, window_id)` → **capture 确认**：地址栏标题变化/页面加载。
5. **弹窗**：`open_app(name, popup=...)`——`popup` 为 str 时 `atspi_click`（label），为 `(x,y)` 时坐标兜底（**京通"我知道了"不在 AT-SPI 树 → popup=(500,1161)**，点一次即止）。
6. **京通内搜索**：`jt_search`（config/layout_900x1280.json）= 京通主页"搜索服务、事项"框 `(564,282)`（AT-SPI `[271] section "￼搜索服务、事项"`）→ 键入"进京证"+回车 → 办事服务"进京证办理" → 点卡（**AT-SPI 坐标 (759,171) 偏移，实际 (200,300)**，坐标兜底）→ 进京证申请页（鲁MD***7、剩余次数、生效/有效期、**申请办证**按钮）。
7. **注意**：搜索框输入时下拉覆盖页面，输入框聚焦后勿再点空白处（会收起下拉）；点结果卡后新窗不自动置前，**必须带前**。

**打开服务号（公众号）——用 `wxlib.open_service`（AT-SPI 优先；实测 2026-12-29 北京大学人民医院服务号 + 2026-12-30 北京市海淀医院服务号/北京市海淀医院，16s；**基线 2026-12-30 '北京普惠健康保' 3/3**）**：
1. **与 open_app 的区别**：服务号打开后是**微信主窗里的聊天窗**（`app_name='wechat'`，title=服务号名），**不是 WeChatAppEx**；`open_app` 硬编码 `find_window(app='WeChatAppEx')` 匹配不到，**必须用 open_service**。
2. **搜索（分步独立调用，不回车）**：`atspi_click(['搜索'])`（无 role，匹配 entry/text "搜索"）→ 坐标兜底 `svc_search.search_box (160,55)`（**实测 2026-12-30 修正**：旧 `(283,68)` 点在"+"钮上、不进搜索框，坐标兜底失效）→ `ctrl+a`（清残留）→ **CJK 剪贴板+Ctrl+V**（`paste(name)`）→ **不回车**。**每步独立调用，不能用 `run_steps` 单批**——搜索下拉是瞬态弹窗，会**抢占焦点**，批内后续 ctrl+v/Return 落在弹窗上、输入丢失（实测 0 字）；独立调用间 driver 重新定向主窗，输入才可靠。
3. **点服务号行（主路径，先于点结果）**：下拉中**服务号红头像行**——`_svc_row_by_icon` 动态红扫描（`/capture` 图标列 x≈0.089-0.139W、y≈0.086-0.37H 第一个红色 cluster = 服务号红头像；网络搜索灰🔍在上、最近使用小程序红头像在下，取第一个；**无 VLM/LLM**）→ 点击 → `find_window(title=名称, app='wechat')`。红扫描失败再 ground（"服务号"分组精确名行），最后 atspi/svc_row 兜底。
4. **回车兜底（case A 精确匹配直开）**：点行不中 → 回车（实测 '北京市海淀医院服务号' / '北京市海淀医院' 回车即开窗，**无需点结果**）。**名称必须带"市"**（真实账号 `北京市海淀医院` / `北京市海淀医院服务号`；字面 '北京海淀医院'（无市）不匹配任何账号，返回 None——不误点）。**回车开"搜一搜"不直开**（'北京普惠健康保'：下拉含 5 条搜索建议 + 服务号 + 小程序，回车开 "北京普惠健康保 - 搜一搜" 新窗）→ **兜底2**：`cleanup_appex('close')` 关"搜一搜"窗（**它弄坏主窗 AT-SPI 树**——degraded 19 元素、读不到搜索框/会话）→ 重开下拉重试点服务号行。**勿点 `(301,737)`**（那是单结果时旧兜底，多结果会误点通讯录联系人）。
5. **带前**：`find_window(title=名称, app='wechat')` → `bring_to_front`。
6. **底部菜单**：`service_menu(pid, win, labels)`——**必须坐标点击**（`config service_menu`：医院信息 (283,1269) / 就医服务 (560,1269) / 个人中心 (833,1269)@900×1280）。**服务号底部菜单是自定义绘制，AT-SPI `push button` 点不动（实测点"就医服务"无效）**；坐标点击才弹子菜单（实测"就医服务"→ 医学知识/电子票据/就诊人管理/我的订单/个人中心 5 项；"医院概况"→ 微官网/医院介绍/医院新闻/医院交通/宣传矩阵 5 项）。**通用化**：① config 精确表 → ② **语义槽位几何兜底**（槽0=医院信息/医院概况，槽1=就医服务/就医指南，槽2=个人中心/便民服务；x=[283,560,833]@900×1280，y=1269）——跨服务号账号通用，`labels` 均不识别则**返回 None 不误点**。
7. **示例**：`open_service('北京市海淀医院服务号', menu='医院概况')`（菜单返回 popup 5 项）；`open_service('北京大学人民医院服务号', menu='就医服务')`；`open_service('北京普惠健康保')`（点服务号红头像行，实测基线 3/3，底部 产品详情/立即参保/服务中心）。**case A（'北京市海淀医院服务号'）补测 2026-12-30 3/3**——红扫描主路径对精确匹配服务号同样有效。

## 6.2 收藏"链接"分类批量复制文章 URL（wxlib.fav_copy_links，实测 79 篇）

**流程（已实测 2026-12-30，900×1280，收藏"链接"79 篇全拿到，全部唯一 URL）**：
1. 主窗侧边栏点"收藏"（`[5] push button` @(31,211)）→ 点"链接"分类（`list item` @(181,235)）。
2. `wxlib.fav_copy_links()`：End 滚到底（最旧）→ 逐屏 PageUp 向上；每篇：
   `get_window_state` 刷新 → list item **`element_token` 双击** → 文章窗口
   → 右键 tab **(200,30)** → 菜单第二项"复制链接" **(320,68)** → 读剪贴板
   → 关窗 **(871,20)** → 回主窗。
3. 返回 `{标题: url}`（每篇增量保存 `out_path`，默认 `/tmp/fav_links.json`）。

**关键（实测踩坑，写 agent 前必读）**：
- **双击必须用 `element_token`**（`get_window_state` **刷新后**才有效；滚动后旧
  token 报 `element_bounds_unavailable` → **每篇重新 get_window_state** 刷新）。
- **文章窗口识别**：`title='微信'` 且 `width=900` 且 `pid≠主窗`（WeChatAppEx 新窗）。
- **复制链接**：右键**必须在 tab 标题文字上 (200,30)**（tab 容器空白/右侧右键不弹
  菜单）；菜单第二项"复制链接" = **(320,68)**（不是旧 (575,68)，已过时）。
- **关文章窗**：点 ✕ **(871,20)**。
- **滚动只响应 End/PageUp/PageDown**（wheel scroll 无效）。
- **URL 重复检测**：复制后 URL == 上篇 → 双击没打开新文章（复制到旧 tab），
  `fav_copy_links` 自动重试（关窗重开双击，≤2 次）。实测 71 篇最终 70 唯一。

**⚠️ "退出登录"对话框（误触后必读，红线）**：
- 双击收藏条目**可能误触发**"退出登录后将无法收到新消息，确定退出登录？"对话框。
- **AT-SPI 检测不到**（`dialog: False`，不暴露文字）——必须**截图/VLM 确认**。
- **取消必须用 `scope=desktop` 点 (500,674)**（"取消"按钮**屏幕坐标**；主窗坐标
  `click(500,674)` **无效**——模态覆盖层拦截，Escape / Tab+Enter 也无效，已实测）。
- **禁止点"确定"（绿色，左侧 @(390,674)）**——会退出登录、收不到新消息。
- 每次双击后**先检查文章窗口**；无文章窗口 → VLM describe 查"退出登录" → 有则
  `scope=desktop` 点 (500,674) 取消 → 跳过该篇（不重试，防死循环）。

## 7. 安全红线（不可违反）

- **WeChat 登录不可丢失**：**禁止重启 `wechat` 容器**、禁止杀微信进程、禁止 `wmctrl -ic`（触发登出确认框；若弹出，在确认框取消按钮处点取消）。**唯一受控例外 = §9 分辨率切换**（必须重启 wechat 才能生效，数据卷保留、登录确认窗点"登录"自动恢复，非扫码，已实测）。
- 窗口 id 每次开关面板/容器重建都会变，**禁止硬编码**；用 `list_windows` 每轮动态解析。
- 提交为**不可逆操作**：点"提交材料"只是弹确认浮层，点"我已知晓，确定报案"才真正提交；点前须确认四栏材料完整性全绿。
- 反欺诈声明必须人工确认，不可跳过。

## 8. 复用清单（容器版，不要重复造轮子）

| 用途 | 复用 |
|---|---|
| MCP 通道客户端 | 原始 HTTP/MCP 调用即可（本 skill 的通道表）；**`wxlib.py::WeChat`**（仓库 `wxlib.py`，agent 无关，token 走 `CUA_ENV_TOKEN`）封装了固化功能：`open_miniprogram` / `open_app`（= `search_and_open` 别名，AT-SPI 全流程 + popup）/ **`open_service`（服务号聊天窗：搜索分步独立调用 + 点服务号红头像行 `_svc_row_by_icon`（无 VLM）+ 回车直开精确匹配兜底 + 关"搜一搜"窗重开下拉兜底2 + 底部菜单坐标点击 `service_menu`（语义槽位通用化））** / `login_recover` / `bring_to_front` / `capture` / `describe` / `vlm` / `is_white` / `cv_locate` / `resolution` / `lock` / `click`（element_token 或 x/y + frame_scale 换算）/ `paste` / `press` / `find_window`（**AND**：title+app）/ `atspi_tree` / `atspi_click`（两遍匹配 + role）/ **`_main_pidwin`**（主窗定位，`app_name=='wechat'` 过滤，防误配 WeChatAppEx 视频号窗）/ **`_open_chat`**（打开会话：聊天列表 ground + `_chat_open` 验证重试 ≤3 次；**勿按 Escape**——实测 2026-12-30 主窗按 Escape 弹"退出登录"确认框）/ **`send_message`**（文本发送，CJK 剪贴板 + Enter）/ **`read_messages`**（**AT-SPI 消息列表**读，ground 兜底）/ **`send_file`**（📁 → GTK 文件对话框 → Ctrl+L 粘贴容器路径 → Enter 真实文件发送，见 §8.2）/ **`read_article`**（收藏文章双击 → 文章窗 → VLM 读正文；`with_text=False` 测定位）/ **`list_sessions`**（会话列表 **ground** 读，不在 AT-SPI 树）；`cua_conn.py::CUA` 是本地 workspace 助手（`D:\workspaces\rpa\cua_conn.py`，仓库未含） |
| 坐标定位 | `cv2.matchTemplate`（v5 模板 `wx_side_*.png`，阈值 0.62）+ 几何常量；**AT-SPI 优先**（element_token），cv2/几何兜底 |
| VLM 判页/读字段 | HTTP 桥 `:3213`（`/vlm/describe`） |
| 模板定位端点 | `vlm-bridge.py`（`/vlm/locate`，templates + anchors） |
| 单持有者租约 | `wechat_lock_acquire/renew/release/status`（DSH 工具）或 HTTP `:5802` |
| 收藏链接 | `fav_copy_links(out_path, max_rounds)`（§6.2：End 到底逐屏 + element_token 双击 + 复制链接 + URL 重复重试 + 退出登录 scope=desktop 取消） |
| 清理小程序 | `cleanup_appex(mode='close'|'kill', host_exec=..., close_xy=(883,32), kill_if_still=True, kill_threshold=0)`——`close` 逐个点窗右上 ✕ 关窗（默认 (883,32)@900×1280；**关后仍 >kill_threshold 个 WeChatAppEx 进程且给了 host_exec → 自动 `kill` 兜底**）；`kill` `docker exec pkill -9 -f WeChatAppEx.real`（需 host_exec）。返回 `{before,after,mode,closed,killed}`。**决策见 §8.1** |
| 接入文档 | `docs/container-connection.md`（仓库 `WalkyL/wechat-use-kiri`） |

### 8.2 会话 / 消息 / 文章（2026-12-30 新增，实测）

| 方法 | 说明 |
|---|---|
| `send_message(name, text)` | `_open_chat`（ground 精确匹配，防误配"文件传输助手图片转文字"）+ 剪贴板 + Enter 发送。实测发"测试-发送消息2-67890"到文件传输助手；**Enter 有效，点"发送"按钮无效**。只发文件传输助手（红线 §7）。 |
| `read_messages(name, n)` | **AT-SPI 优先**读消息区：`role='list' label='消息'` 的 `list item`（label=文本，x>300），时间戳（HH:MM / 星期X HH:MM）过滤——实测 2026-12-30 秒级、12 条；ground 兜底（30.7s 且混入顶部"AI搜索每月白送"推荐卡）。**内容准确性已验证**（2026-12-30：9 条消息精确按序一致）。返回 `{ok, messages, elements}`。 |
| `send_file(name, path)` | 微信 Linux 4.1.13 **真实文件发送**：📁(文件)按钮点击 → **GTK 文件对话框**（原生，不需 `xdg-desktop-portal`）→ **Ctrl+L** 聚焦路径栏 → **剪贴板粘贴容器内绝对路径**（`clipboard_write` + Ctrl+V，CJK 路径可）→ **Enter** 确认选择（文件进入**输入框附件区**待发送）→ **点右下角"发送"按钮**（AT-SPI 精确 `label=='发送'`，兜底 (878,1260)）→ 文件真正发出（消息区出现"文件名+大小+微信电脑版"文件卡片，附件区清空）。对话框未弹则重试 📁 点击（≤3 次），仍不弹返回 `mode='no-file-dialog'`（**不再回退文本**——实测 2026-12-30 回退 Enter 误触发"退出登录"弹窗，已废弃）。`path` 必须是**容器内真实存在的绝对路径**（644 权限），微信读容器挂载 `/config/...`。返回 `mode='real-file'`（已点发送）/ `'real-file-unverified'`（未确认关闭，文件可能未发送）。 |
| `read_article(title, with_text=True)` | 收藏"链接"分类文章**双击** → 文章窗（title=微信, pid≠主窗）→ 关服务号窗（防挡）→ VLM 读正文（`with_text=False` 跳过 describe，**基线测定位**）。实测读"扔掉 PD 和 QEMU，我自己写了个开源虚拟机"（Akarin Lab）**基线 3/3**。**双击可能误触发"退出登录"对话框**（AT-SPI 检测不到）→ 必须截图确认，`scope=desktop` 点 (500,674) **取消**（禁点确定）。**服务号独立窗消息区空白**（网络加载失败），改用收藏文章。 |
| `list_sessions()` | **ground 读**左侧会话列表（标题；**不在 AT-SPI 树**——实测 0 list item，自定义渲染）。实测 2026-12-30 19 会话 ~39s（标题有 OCR 微误差）。VLM describe 倾向读"有未读红点"会话，上方无未读可能不列。 |

### 8.1 清理小程序（cleanup_appex）决策与事实

**目标**：释放小程序窗/WeChatAppEx 进程内存；**wechat 主进程 + 登录始终保留**（红线 §7 不违反）。

| 模式 | 动作 | 实测结果（2026-12-29） |
|---|---|---|
| `close`（默认） | 逐个 `bring_to_front` + 点窗右上 ✕（`close_xy`，frame_scale 自动换算） | 2 窗关掉；进程 15→11（**窗进程退、主/子进程留**） |
| `kill` | `docker exec ... pkill -9 -f WeChatAppEx.real` | rc=0 但 **wechat 主进程自动重启 WeChatAppEx**（after≈10）——**清不干净** |

**决策**：日常用完 → `close`（关窗即可，登录不丢）；`close` 关后仍有残留进程（>kill_threshold，默认 0=任意残留）且给了 `host_exec` → 自动 `kill` 兜底。白屏/卡死崩溃恢复 → 直接 `mode='kill'`。**注意**：`kill` 后微信会自动拉起小程序浏览器（WeChatAppEx 永不归 0）——`close`/`kill` 都是**释放窗口/缓解**，非彻底清 0；真正的全清只能停 `wechat` 容器（**丢登录，红线**，除非是 §9 分辨率切换的受控例外）。

**用法**（宿主侧 host_exec）：
```python
from wxlib import WeChat
import subprocess
def host_exec(cmd):
    return subprocess.run(cmd, shell=True, capture_output=True, text=True).stdout

wx = WeChat(token=...)
wx.cleanup_appex(mode='close')                        # 关窗；残留进程>0 且给 host_exec → 自动 kill 兜底
wx.cleanup_appex(mode='close', host_exec=host_exec)   # 同上，含兜底
wx.cleanup_appex(mode='kill', host_exec=host_exec)    # 崩溃恢复：直接强杀
```

**原则**：新增类目/页面 → 改模板/阈值/几何常量，**不新写循环**；历史 VM 通道脚本（`im_api`、`vm_exec.py`、`loc487.py`、`xdotool` 直调）不再用于容器。

## 附录 A：MCP 截图受限 + 桥 `/capture` 替代

**现象**：`get_window_state` 截图 → `Capture error: Permission denied (os error 13)`（容器/`cua-spacesd` 重启后）。
**根因**：cua-driver（cua-spacesd）与 wechat 的 Xvfb `:0` **跨容器**，MIT-SHM（`XShmGetImage`）用的 `/dev/shm` 不共享（docker 每容器独立 shm）→ XSHM 截图 EACCES 且不回退；wechat 内无抓图工具（ffmpeg/xwd/import 缺）。
**替代（已验证）**：桥 `GET /capture`（ffmpeg x11grab 走 XGetImage，**1024×768 可靠**）——**截图用 `/capture`，不用 MCP 截图**。
**重建失败修复**：cua-spacesd 报 `libXtst.so.6: cannot open shared object file`（Exited 127）→ Dockerfile.vlm 的 apt 加 **`libxtst6`**。
**红线**：只重建 `cua-spacesd`；**不重启 `wechat`**（丢登录）。

## 9. 多分辨率启动

分辨率两处**必须同步**：`DISPLAY_WIDTH`/`DISPLAY_HEIGHT`（compose `wechat`，Xvfb）+ `CUA_VLM_SIZE`（`.env`，桥截图/VLM prompt）。**启动时选**：主机 `./set_resolution.sh 1280x1024`（改 `.env` 三处 + 重启 wechat + cua-spacesd）。**副作用**：重启 wechat（微信重启）；数据卷保留、登录自动恢复——重启出"登录确认窗"（账号已识别，点"登录"即恢复，非扫码；实测连续 4 次重启全恢复）。

**实测规律（跨分辨率通用）**：
- **模板通用**：左边栏图标 36×36 **固定像素不随分辨率缩放**——1024×768 模板在 1280×1024/1024×1280/900×1280/1280×1280 匹配 **score=1.0000** → **一套模板**（`templates/shared/wx_side_*.png`）。
- **布局公式**（`config/layout.json`）：`icon_x=14`、`icon_size=36`；顶部 6 个中心 y **固定** `[121,168,213,260,307,355]`；底部 2 个 = `H-84`/`H-34`。每分辨率实测：`config/layout_<res>.json`。
- **agent 零调**：启动 → 桥 `GET /health` 的 `size` → layout.json 公式生成 `centers_y` + shared 模板 → 直接定位（不费劲调）。
- **cua-driver（MCP）click 坐标是 get_window_state 截图帧**：大屏（>1.15MP，如 1280×1280）截图被缩放（frame_scale=0.8375），CV2 /capture 给的是全帧坐标，**须乘 frame_scale 再 click**（wxlib.click 已自动处理；裸 MCP click 需自己换算，否则点偏——实测 1280×1280 点 (32,355) 落到 (38,424)）。**桥**自动读 `CUA_VLM_SIZE`。

**agent 请求分辨率**：`POST http://192.168.1.35:3214/resolution {"size":"1024x1280"}`（Bearer 同 `CUA_ENV_TOKEN`；白名单 7 个，其他 422；`resolution-ctl` 容器只挂宿主 `docker.sock`、走 Docker Engine API 重建 wechat+cua-spacesd，**不依赖宿主 systemd/docker CLI，任何 Docker 主机 `docker compose up -d` 即起**）→ 等 ~45s → **点一次"登录"确认**（优先 AT-SPI `[1] push button "登录"`；**AT-SPI degraded 时用坐标 click，窗口本地 (140,300)**，foreground click）→ `/health` 的 `size` 验证 → layout.json 公式定位。`GET /resolution` 查当前。

**已验证 7 分辨率**：1024×768（默认）、1280×1024、1024×1280、900×1280、**1280×1280**、960×1280、980×1280（`resolution_ctl.py` `ALLOWED` 7 个；960/980 布局见 `config/layout_<res>.json`，980 仅 AT-SPI 流可用，cv2 兜底需补布局）。

## 10. 成功率基线（AT-SPI + 像素/ground，无 LLM describe）

2026-12-30 @900×1280，每动作 3 次，仅 **AT-SPI 树 + 确定性像素/ground**（**不含 `vlm describe`**）：

| 动作 | 成功率 | 路径 | 耗时/次 |
|---|---|---|---|
| `open_chat('文件传输助手')` | 3/3 | 搜索 + ground 精确匹配 + 点击 | ~25s（ground） |
| `open_service('北京普惠健康保' / '北京市海淀医院服务号')` | **3/3（两种）** | 搜索（不回车）→ **点服务号红头像行**（`_svc_row_by_icon`，无 VLM） | ~10s |
| `send_message('文件传输助手')` | 3/3 | `_open_chat` + 剪贴板 + Enter | ~30s |
| `read_messages('文件传输助手')` | 3/3 | **AT-SPI 消息列表**（list item，x>300；时间戳过滤） | ~27s（其中 `_open_chat` ground ~25s） |
| `read_article()` | 3/3 | 收藏"链接"双击（AT-SPI）→ 文章窗（`with_text=False` 测定位） | ~11.5s |
| `list_sessions()` | 3/3 | **ground 读**左侧会话列表（**不在 AT-SPI 树**） | ~24-39s |
| `send_file()` | 3/3 | 📁 → **GTK 文件对话框** → Ctrl+L 粘贴容器路径 → Enter（入附件区）→ **点"发送"按钮** → 消息区出现**文件卡片**（文件名+大小+微信电脑版，2026-12-30 3/3） | ~40s |

**要点**：
- `read_messages`/`list_sessions` 的 ground 慢（25-39s），**AT-SPI 消息列表是秒级**；会话列表 ground 标题有 OCR 微误差。
- `open_service` 回车会开"搜一搜"并**弄坏主窗 AT-SPI 树**（degraded 19 元素）→ 改**不回车点红头像行**。
- `search_box` 修正为 `(160,55)`（旧 `(283,68)` 点在"+"钮上）。
- `send_file` 真实文件：📁 → **GTK 对话框** → Ctrl+L 粘贴容器路径 → Enter（文件**入附件区**）→ **点"发送"按钮**（AT-SPI `label=='发送'`，兜底 (878,1260)）→ 消息区出现文件卡片（3/3，2026-12-30）；对话框不弹重试 ≤3 次，仍不弹返回 `mode='no-file-dialog'`（**不回退文本**——Enter 会误触发"退出登录"弹窗，已废弃）；`_open_chat` **勿按 Escape**（同样弹"退出登录"确认框），见 §8.2。
