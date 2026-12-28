# wechat-use-kiri

Give AI agents a real WeChat desktop they can see and operate.

> **About this repository:** `wechat-use-kiri` preserves the version of
> `wechat-use` that was running in the `wechat-use-kiri` container
> (**v0.1.1, commit `ca7694a`**) when this snapshot was taken. It is operated
> with the [kiri](https://runkiri.com) container runtime (image
> `ghcr.io/invzhi/wechat-use-wechat:0.1`). See
> [`invzhi/wechat-use`](https://github.com/invzhi/wechat-use) for the upstream
> project.

wechat-use-kiri provides a persistent, agent-ready Linux WeChat environment. An AI agent connects to a token-protected MCP endpoint to automate the desktop, while a human can use the same environment in a browser to sign in, supervise the agent, or take over when needed.

Docker packages WeChat, its desktop dependencies, Chinese input support, and the automation service into a reproducible environment. It is the delivery mechanism; the goal is to make WeChat a practical tool for AI agents.

## What it provides

- **MCP desktop automation:** Let compatible AI agents interact with WeChat through a single automation endpoint.
- **A real desktop:** Preserve the full WeChat graphical interface instead of relying on an unofficial chat API.
- **Human supervision and handoff:** Open the same desktop in a browser to scan the login QR code, inspect the agent's work, or take control.
- **Persistent workspaces:** Keep login state and received files across restarts and updates.
- **Reproducible deployment:** Use Docker Compose to run the desktop and automation service with their required dependencies.

## How it works

```text
AI agent -> MCP -> Automation service -> Linux WeChat desktop <- Browser - Human
```

The agent and the human share the same WeChat session. The MCP endpoint is intended for agent automation; browser access is intended for setup, supervision, and manual intervention.

## Verified run experience

Three settings below were settled by running this stack against a real WeChat
account. They are applied in `compose.yaml` / `Dockerfile` by default.

| Setting | Value | Why |
|---|---|---|
| Desktop resolution | `DISPLAY_WIDTH=1024`, `DISPLAY_HEIGHT=768` | the resolution every script, coordinate table and VLM grounding box in this project is based on; keep it, do not let the Xvnc default grow to 1920×1080 |
| Mini-program support | `cap_add: SYS_ADMIN, SYS_PTRACE` + `LIBGL_ALWAYS_SOFTWARE=1` / `GALLIUM_DRIVER=llvmpipe` / `ELECTRON_DISABLE_GPU=1` | WeChatAppEx (the Chromium mini-program renderer) must create PID/network namespaces for its sandbox — the container refuses them by default (`EPERM`) and every renderer crashes at start. The caps plus software GL are what make mini-programs actually open. Together with the `--no-sandbox` wrapper in `wechat/Dockerfile.ns` they form two layers of the same fix. |
| Synthetic input | `libxtst6` in the automation image | the driver's background (XTest) pointer path needs the XTest extension library; without it pixel clicks report `background_unavailable` and only foreground activation works |
| Session after a stack or host switch | move `wechat/.xwechat` **and** `wechat/xwechat_files` as a whole before `up` | WeChat does not ask for a QR code again: it opens on the **login confirmation** page (avatar and account already selected) and the **登录** button re-attaches the existing session. Only a fresh container with no data ever needs a real sign-in. Copy the data while WeChat is stopped, not while it is writing. |
| Reproducible builds | `RUN chmod +x` on every `COPY`d binary/script | a package created on Windows loses the execute bit, so a `COPY`d `wechat-lock`, `wechat-webrtc` or `ffmpeg-min` can land `0644` and the image's `ENTRYPOINT` dies with `permission denied`. Each Dockerfile chmods its own binaries explicitly. |
| Template grounding accuracy | `POST /vlm/locate` with reference templates | re-tested on the 1024×768 WeChat window against all three models. Multi-template batches hallucinate: `qwen3-vl-8b` returns an evenly spaced y sequence (72 px pitch) instead of the real 48 px pitch, `qwen2.5-vl-7b` does the same and misses 4 of 8 targets, and `fara1.5-9b` (GUI-tuned) finds the right control semantically but lands y ~35 px low. x is accurate (±4 px) everywhere. Single-target grounding becomes usable only with a **geometry anchor in the prompt** (icon-column x, icon height, vertical pitch, top-icon y): with it `qwen3-vl-8b` returned y0=121 for a target whose centre is y=121; without it the same call returned y=447. Deterministic `cv2.matchTemplate` with the v5 icon crops is the only exact path: 8/8 hits at 0.997–1.000 score with a (0,0) offset. So: click via template matching, use the VLM for page identification and field reading. |
| Reasoning-model output | `reasoning_effort: "none"` plus a `reasoning_content` fallback in `vlm-bridge.py` | LM Studio puts reasoning-model answers (`fara1.5-9b`) in `reasoning_content` and leaves `content` empty, so the bridge read an empty response. Disabling reasoning moves the answer back into `content` (verified on both `qwen3-vl-8b` and `fara1.5-9b`); the bridge also falls back to `reasoning_content` and tolerates fara's JSONL output (`}}]` tail instead of `]`). |

## Requirements

- A computer with Docker Engine and Docker Compose.
- A WeChat account and a residential IP address.
- Available ports `5800` for the browser desktop and `3211` for automation.

> **Important:** Do not run WeChat without a residential IP address.

## Get started

1. Create your local configuration:

   ```sh
   cp .env.example .env
   ```

2. Generate a private automation token:

   ```sh
   openssl rand -hex 32
   ```

   Add it to `.env`:

   ```dotenv
   CUA_ENV_TOKEN=your-generated-token
   ```

3. Start the WeChat workspace:

   ```sh
   docker compose up -d
   ```

4. Open <http://localhost:5800> and scan the QR code to sign in.

If you are accessing WeChat from another computer, replace `localhost` with the Docker host's address. Only use a trusted network or a secure tunnel.

## Connect an AI agent

Configure an MCP-compatible agent with this endpoint:

```text
http://localhost:3211/mcp
```

Use the token from `.env` as a bearer token:

```text
Authorization: Bearer <CUA_ENV_TOKEN>
```

Once connected, the agent can automate the same desktop visible in your browser. Keep the browser session available for QR-code sign-in, verification challenges, and any actions that require human approval.

## External VLM (optional)

The automation container ships a configurable **external VLM bridge** on port `3213`, next to the MCP surface. It lets the automation layer interpret the live desktop with a vision-language model that lives *outside* the container.

Set these in `.env`:

```dotenv
CUA_VLM_URL=http://192.168.1.24:1234/v1   # OpenAI-compatible base URL
CUA_VLM_TOKEN=                            # optional bearer token
CUA_VLM_MODEL=qwen3-vl-8b                 # model name
CUA_VLM_REQUIRE_TOKEN=1                   # require CUA_ENV_TOKEN on the bridge
```

Then the container exposes:

```text
POST http://<host>:3213/vlm/describe   {"query": "What screen is this?"}
POST http://<host>:3213/vlm/ground     {"query": "Find the send button"}
GET  http://<host>:3213/health
```

`/vlm/describe` returns the model's description of the current screen; `/vlm/ground` asks for a JSON array of visible elements with absolute pixel boxes. The bridge captures the same Xvnc desktop the MCP server automates, so the agent and the VLM always see the same frame. Both endpoints require `Authorization: Bearer <CUA_ENV_TOKEN>` when `CUA_VLM_REQUIRE_TOKEN=1`.

The published `ghcr.io/invzhi/wechat-use-cua-spacesd:0.1` image ships **only the bare driver binary** — no `vlm-bridge.py`, no `python3`, no `ffmpeg`, and `Entrypoint` is the driver itself. Without the layered local image the bridge simply does not start: port `3213` is the driver's own port, so `/health` and `/vlm/describe` answer nothing. Build the local image first (see [Local images](#local-images)).

## WebRTC broadcast (optional)

A separate service publishes the live WeChat desktop over WebRTC, so a browser can watch the agent work in real time without the VNC browser page.

It captures the same Xvnc desktop (`:0`) with `ffmpeg`, encodes it to VP8 and serves it over WebRTC; signaling runs on port `5801`.

Build the image (the `wechat-webrtc` binary is committed in this repo, so the build context is already complete):

```sh
docker build -t ghcr.io/invzhi/wechat-use-webrtc:0.1 -f Dockerfile.webrtc .
```

The compose `webrtc` service uses host networking so the WebRTC media (UDP) and the signaling (`5801`) are reachable from clients. Open:

```text
http://<host>:5801/
```

A viewer page opens and connects to the stream. Optional settings: `WEBRTC_FPS` (default `10`) and `WEBRTC_BITRATE_KBPS` (default `2000`).

## Local images

Three services run from locally built images because their binaries are not published:

| Image | Dockerfile | What it adds |
|---|---|---|
| `wechat-use-cua-spacesd:0.1vlm` | `Dockerfile.vlm` | layers the repo's `vlm-bridge.py` + `entrypoint.sh` onto `ghcr.io/invzhi/wechat-use-cua-spacesd:0.1`, installing `python3` and `ffmpeg`; the driver stays at 0.22.0 |
| `wechat-use-lock:0.1` | `Dockerfile.lock` | COPYs the pre-built `wechat-lock` static binary |
| `wechat-use-webrtc:0.1min2` | `Dockerfile.webrtc` | COPYs the pre-built `wechat-webrtc` static binary |

Build from the repository root:

```sh
docker build -t wechat-use-cua-spacesd:0.1vlm -f Dockerfile.vlm .
docker build -t wechat-use-lock:0.1 -f Dockerfile.lock .
docker build -t wechat-use-webrtc:0.1min2 -f Dockerfile.webrtc .
```

`Dockerfile.vlm` needs only the repository root (it copies `vlm-bridge.py` and `entrypoint.sh`). `Dockerfile.lock` and `Dockerfile.webrtc` COPY pre-built binaries (`wechat-lock` / `wechat-webrtc` + `ffmpeg-min`) that are **committed in this repo** — nothing is compiled inside the image, so the repository is self-contained: a fresh clone can build all three images without a Rust toolchain or external artifacts. `compose.yaml` references these local tags, so build them before `docker compose up -d`, or point the services at published images.

## Your data

WeChat saves your login state and files in:

- `wechat/.xwechat`
- `wechat/xwechat_files`

Keep both directories to preserve your agent's workspace when updating or restarting. Back them up regularly, and stop WeChat before making a backup:

```sh
docker compose down
```

These directories contain sensitive account data and personal files. Keep them private.

## Security

The browser desktop does not include authentication or encryption. Do not expose ports `5800` or `3211` to the public internet. Use a trusted local network, firewall rules, or a secure tunnel, and keep your automation token private.

An agent operating WeChat can act through your account and access information available in the desktop session. Supervise its actions, limit access to trusted agents, and require human confirmation for sensitive operations.
