<p align="center">
  <img src="docs/assets/banner.png" width="100%" alt="Agent Fingerprint Browser">
</p>

# Agent Fingerprint Browser

[![Chromium](https://img.shields.io/badge/Apostate%20Chromium-155.0.8059-2563eb?style=flat-square)](https://github.com/heretic-tech/apostate)
[![sing-box](https://img.shields.io/badge/sing--box-v1.14.4-7c3aed?style=flat-square)](https://github.com/SagerNet/sing-box)
[![MCP](https://img.shields.io/badge/MCP-stdio%20JSON--RPC%202.0-10b981?style=flat-square)](#按需接入-ai-助手mcp)
[![License: MIT](https://img.shields.io/badge/License-MIT-f59e0b?style=flat-square)](LICENSE)

一个自托管在 Linux 服务器上的多环境指纹浏览器，主要用来长期维护各种需要环境隔离的账号。

每个工作区有独立的浏览器 Profile、Cookie、指纹参数和代理出口，平时直接通过网页（noVNC）或 RDP 远程桌面登录操作；同时附带一套受控的 CDP 网关和 MCP 工具，方便日常维护账号时让 AI 助手（Hermes、Claude Code、Codex、Cursor 等）帮忙打下手。

---

## 界面预览

**Web 多环境管理台**（工作区列表、标签筛选、OS / 语言 / DPR / 窗口尺寸、脱敏代理状态与每环境独立的 Agent 开关）：

![Web 多环境管理台](docs/assets/screenshot-console.png)

| 多窗口彩色边框远程桌面（Xorg + `fp_decor`） | 内置指纹参数核验页（`/fp-check`） |
| :---: | :---: |
| ![多窗口彩色边框远程桌面](docs/assets/screenshot-desktop.png) | ![指纹参数核验页](docs/assets/screenshot-fp-check.png) |

---

## 主要功能

### 1. 多账号环境隔离
- **单容器多开与可插拔内核**：默认基于真正开源的 C++ 指纹内核 [heretic-tech/apostate](https://github.com/heretic-tech/apostate)（Chromium `155.0.8059.31`，无 `WidevineCdm` 跨系统泄露，支持 GPU/WebGPU、Canvas 确定性边缘噪声、4 路一致 `deviceMemory`），通过 `server/fp_manager_pkg/browser_engine.py` 的 `BrowserEngineAdapter` 接口支持随时切换其他 Chromium 兼容内核（也保留 `FP_BROWSER_ENGINE=adryfish-chromium` 兼容适配器）。工作区浏览器默认以容器内独立非 root 用户（`fpbrowser`）运行，同时解锁 Linux 端 WebGPU 适配器并与宿主机/管理器敏感文件（`profiles.json`、`/run/fp-internal.token`）做 UID 隔离。
- **独立指纹配置**：每个环境可以分别设置指纹 Seed（自动生成时保障低 12 位互不冲突）、模拟系统（`windows` / `macos` / `linux`）、语言、时区、DPR 缩放（`1.0` / `1.25` / `1.5`）、窗口尺寸和媒体设备模式（模拟设备 / 无设备 / 真实设备）。
- **语言与字体隔离**：镜像内置 12 种常用 UTF-8 系统 Locale（遇到未内置的 Locale 会安全回退到 `C.UTF-8`）及常用开源字体，同时支持将真实的 Windows / macOS 字体放到 `./profile/_fp_fonts` 目录自动挂入 `fontconfig`（无需重建镜像）。
- **自带指纹核验页**：内置 `/fp-check` 页面，打开即可直接核对当前窗口的 UA、语言、`Intl` 时区、屏幕/窗口尺寸、DPR、WebGL、WebGPU、Canvas `toDataURL === toBlob` 一致性和媒体设备是否与配置一致。

### 2. 每个环境独立代理出口
- 内置 `sing-box v1.14.4`，在管理台给某个环境贴一条代理链接后，会自动为该环境分配单独的本地代理端口，并强制走远端解析 DNS，防止本地 DNS 泄露。
- 支持常见节点协议：`ss`、`ss2022`、`vless`（含 Reality / Vision）、`vmess`、`trojan`、`hy2`、`tuic`、`socks5`、`http`。
- 切换代理前会先用 `sing-box check` 和临时端口预检，热切换失败会自动回滚到原来的节点，不会把正在用的账号静默切回直连。

### 3. 远程操作与管理台
- **Web 管理台（`:9300`）**：创建、编辑、启停工作区，给不同账号打标签（如按业务、平台或地区分组），支持右侧栏多选标签和 `AND / OR` 筛选。
- **网页桌面 + RDP 双入口**：支持在浏览器里通过 noVNC 直接看和操作远程桌面，也支持用 RDP 客户端（启用 H.264 编码）直连，延迟更低。配合 Caddy `forward_auth` 可以做到登录一次管理台，24 小时内打开远程桌面免重复输密码；退出登录时会立即断开已有的 VNC 连接。
- **窗口颜色标识**：桌面上的每个浏览器窗口外围会画一圈对应颜色的鼠标穿透边框和顶部标签，开多个账号时一眼能分清哪个窗口是哪个环境。

### 4. 可选的 AI 辅助维护（CDP 网关 + MCP）
AI 接口是可选功能，用来在维护账号时减少重复操作（比如定时查看页面状态、填表、点按钮、批量核对信息等）：
- **按环境单独授权**：每个环境都有独立的 `agent_enabled` 开关。不勾选的重要账号对 AI 完全不可见，即使拿到网关地址也无法访问。
- **不往网页里注入脚本**：`mcp/fp_browser_mcp.py` 直接走原生 CDP，不依赖 Playwright/Puppeteer，也不向网页注入 JS 标注层；需要视觉定位时在客户端本地用 Pillow 给截图画 `[N]` 编号框，页面 DOM 保持干净。
- **聊天优先，不抢焦点**：遇到登录过期、二次验证（2FA）或人机验证，Agent 停止当前流程并先在聊天中说明。用户选择接管后，只隔离对应工作区的 Agent 读写和截屏，不自动激活窗口或增加管理台主动提醒；人工结束后在该工作区点“完成接管”。其他工作区不受影响。 检测到门禁与用户主动接管是两件事：检测端不能自动启动接管、弹窗或更改工作区状态。
- **防并发撞车**：如果你同时跑多个 Agent 任务，网关层带工作区排他租约（默认 120 秒自动续期）和按标签自动领取空闲环境，也提供硬件级拦截写操作的只读检查模式（`readonly`）。

---

## 整体结构

```mermaid
flowchart LR
    Human["你（浏览器 / RDP）"] -->|"Web 管理台 :9300"| MGR
    Human -->|"noVNC :6081 / H.264 RDP :53389"| X11

    Agent["AI 助手（可选）"] <-->|"MCP stdio"| MCP["fp_browser_mcp.py"]
    MCP <-->|"HTTPS / WSS (Token + Lease)"| GW

    subgraph Container["Docker Compose（专用桥接网络 fp-net）"]
        MGR["fp_manager.py（环境管理 / 控制台 / 代理调度）"]
        GW["fp-gateway :9224（CDP 鉴权 / 租约锁 / 只读过滤）"]
        X11["Xorg :99 + Openbox + 彩色窗口边框"]
        SB["sing-box（按环境独立代理端口）"]
        E1["env-01 (Apostate 155 / fpbrowser)"]
        E2["env-02 .. env-N (Apostate 155 / fpbrowser)"]

        GW <-->|"内部鉴权"| MGR
        GW <-->|"CDP"| E1
        GW <-->|"CDP"| E2
        MGR --> SB
        MGR --> E1
        MGR --> E2
        SB --> E2
        X11 -.-> E1
        X11 -.-> E2
    end
```

---

## 快速部署（Docker Compose）

### 1. 前置条件
- Linux 服务器（推荐 Debian 12+ / Ubuntu 22.04+，`x86_64`）
- Docker 24+ 与 Docker Compose v2

### 2. 配置环境变量

```bash
git clone https://github.com/ashvvvvv/agent-fingerprint-browser.git
cd agent-fingerprint-browser
cp .env.example server/.env
```

生成两个随机密钥，填入 `server/.env`：

```bash
openssl rand -hex 24   # 填入 CDP_TOKEN
openssl rand -hex 32   # 填入 MANAGER_INTERNAL_TOKEN
```

主要配置项说明（完整模板见 [`.env.example`](.env.example)）：

| 变量名 | 必填 | 默认值 / 说明 |
| :--- | :---: | :--- |
| `ADMIN_PASSWORD` | 是 | Web 管理台（`:9300`）登录密码（带失败限速与 PBKDF2 校验） |
| `CDP_TOKEN` | 是 | CDP 网关路径鉴权密钥；为空时网关拒绝启动 |
| `MANAGER_INTERNAL_TOKEN` | 是 | 容器内部组件通信密钥（`X-Internal-Token`），与 `CDP_TOKEN` 独立 |
| `RDP_USER` / `RDP_PASSWORD` | 是 | H.264 RDP 远程桌面登录账号和密码 |
| `ENABLE_NOVNC` | 否 | 默认 `true`；只用 RDP 时可设为 `false` 关闭网页桌面 |
| `VNC_PASSWORD` | 条件必填 | `ENABLE_NOVNC=true` 时必填，强制 `VncAuth`（缺失会中止启动，不会无密运行） |
| `PUBLIC_GATEWAY_URL` | 否 | 公网网关地址（如 `https://cdp.example.com`），用于管理台展示 |
| `PUBLIC_WS_BASE` | 否 | 公网 WSS 地址（如 `wss://cdp.example.com`），用于重写 CDP WebSocket 地址 |
| `FP_BROWSER_ENGINE` | 否 | 默认 `apostate-chromium`（Chromium 155）；可选 `adryfish-chromium` 回退旧适配器 |
| `FP_USE_SANDBOX` | 否 | 默认 `auto`（宿主机允许非特权 userns 时自动启用真实沙箱并去掉 `--no-sandbox` 提示条） |
| `FP_APOSTATE_NOISE` | 否 | 默认 `false`（100% 原生像素，通过 PixelScan 无伪装检测）；可在控制台按工作区独立开启 `--fingerprint-noise`（同机同系统多号拆分 Canvas 哈希，但可能触发反噪点标记） |
| `FP_SEED` / `FP_PLATFORM` | 否 | 默认环境 `env-01` 的初始种子和平台（`windows` / `macos` / `linux`） |
| `FP_LANG` / `FP_TIMEZONE` | 否 | 默认环境的语言（如 `en-US`）与时区（如 `UTC`、`Asia/Shanghai`） |
| `SCREEN_SIZE` | 否 | 虚拟桌面分辨率，默认 `1920,1080` |

### 3. 构建并启动

```bash
cd server
docker compose up -d --build
```

> [!NOTE]
> `fp-browser` 与 `fp-gateway` 通过专用 Docker 桥接网络 `fp-net` 通信，拥有各自独立的网络命名空间与健康检查。单独重建 `fp-browser` 或 `fp-gateway` 后，网关会通过短 TTL DNS 自动重新解析并恢复连接，无需强制联动重启两个容器。

### 4. 端口与反向代理

| 宿主机端口 | 容器端口 | 用途 | 建议 |
| :--- | :---: | :--- | :--- |
| `0.0.0.0:53389` | `3389/tcp` | H.264 RDP 远程桌面 | 按需放行，建议配合防火墙限制来源 IP |
| `127.0.0.1:6081` | `6080/tcp` | Web noVNC 远程桌面 | 仅本机监听，通过 Caddy 反代 |
| `127.0.0.1:9300` | `9300/tcp` | Web 管理台与 `/fp-check` | 仅本机监听，挂在反代 `/panel/*` 下 |
| `127.0.0.1:9224` | `9224/tcp` | 受控 CDP 网关 | 仅本机监听，反代为单独域名（如果不用 AI 接口可不暴露） |

<details>
<summary>Caddyfile 反向代理参考（一次登录，同时保护管理台和网页桌面）</summary>

```caddyfile
{
    admin localhost:2019
}

browser.example.com {
    encode zstd gzip
    redir /panel /panel/ 308
    handle_path /panel/* {
        reverse_proxy 127.0.0.1:9300 {
            header_up X-Real-IP {client_ip}
            header_up X-Forwarded-For {client_ip}
        }
    }
    handle {
        forward_auth 127.0.0.1:9300 {
            uri /api/auth/verify?next={uri}
        }
        @websockify path /websockify /websockify/*
        handle @websockify {
            reverse_proxy 127.0.0.1:6081 {
                flush_interval -1
                transport http {
                    keepalive off
                }
            }
        }
        @novnc_static path /app/* /core/* /vendor/* /fp-ui.css /fp-sso.js /fp-favicon.svg /defaults.json /mandatory.json /package.json
        handle @novnc_static {
            reverse_proxy 127.0.0.1:6081 {
                @ok status 200
                handle_response @ok {
                    header Cache-Control "private, max-age=3600"
                    copy_response
                }
                transport http {
                    keepalive 15s
                    keepalive_idle_conns 4
                }
            }
        }
        handle {
            header Cache-Control "no-store"
            reverse_proxy 127.0.0.1:6081 {
                flush_interval -1
                transport http {
                    keepalive 15s
                    keepalive_idle_conns 4
                }
            }
        }
    }
}

cdp.example.com {
    reverse_proxy 127.0.0.1:9224
}
```

> 说明：标准 RFB `VncAuth` 协议只校验密码前 8 位，这里仅作为本机回环的纵深校验；外网准入由 `ADMIN_PASSWORD` + `forward_auth`（24 小时滑动 Cookie）控制。

</details>

---

## 代理协议支持与切换说明

在管理台编辑环境时直接填入单条代理链接即可（留空为直连），前端和 API 仅回显脱敏摘要（`<scheme>://***@<host>:<port>`），运行时配置文件权限为 `0600`。

| 协议 | 链接前缀 | 示例格式（占位符） |
| :--- | :--- | :--- |
| Shadowsocks | `ss://` | `ss://aes-256-gcm:<PASSWORD>@proxy.example.com:8388#node` |
| Shadowsocks 2022 | `ss://` | `ss://2022-blake3-aes-256-gcm:<BASE64_KEY>@proxy.example.com:8389#ss2022` |
| VLESS | `vless://` | `vless://<UUID>@proxy.example.com:443?security=reality&sni=www.example.com&fp=chrome&pbk=<KEY>&sid=<SID>&type=tcp&flow=xtls-rprx-vision#reality` |
| VMess | `vmess://` | `vmess://<BASE64_ENCODED_VMESS_JSON>` |
| Trojan | `trojan://` | `trojan://<PASSWORD>@proxy.example.com:443?security=tls&sni=proxy.example.com&type=ws&path=/ws#trojan` |
| Hysteria 2 | `hy2://` / `hysteria2://` | `hy2://<PASSWORD>@proxy.example.com:8443?sni=proxy.example.com&obfs=salamander&obfs-password=<OBFS_PW>#hy2` |
| TUIC v5 | `tuic://` | `tuic://<UUID>:<PASSWORD>@proxy.example.com:8444?congestion_control=bbr&alpn=h3&sni=proxy.example.com#tuic` |
| SOCKS | `socks5://` / `socks5h://` / `socks4://` | `socks5://<USER>:<PASS>@198.51.100.10:1080` |
| HTTP / HTTPS | `http://` / `https://` | `http://<USER>:<PASS>@198.51.100.10:8080` |

**运行中修改代理的行为**：
- **代理 A 换到代理 B**：先在临时端口验证代理 B 可用，再热切换到当前环境的固定端口；如果失败会自动拉回代理 A。
- **直连与代理互切**：运行中的浏览器由于启动参数已固定，在 Web 管理台保存后会保持当前网络不断线并标记“配置待重启生效”，需要时手动点击“重启浏览器进程”即可切换；如需一步生效，可通过管理 API `PATCH /api/profiles/<env_id>` 传入 `apply_immediately: true` 自动重启该窗口（若存在活跃 AI 租约、直连会话或待人工接管状态，默认返回 `409` 拦截防误杀，除非显式传 `force: true`）。

---

## 按需接入 AI 助手（MCP）

如果你只需要手动在远程桌面维护账号，这一步可以跳过。需要让 AI 助手帮忙操作已授权环境时，在运行 AI 客户端的机器上安装 MCP 依赖即可（Python 3.10+，支持 Linux / macOS / Windows）：

```bash
# Linux / macOS
python3 -m venv ~/.fp-browser-venv
~/.fp-browser-venv/bin/pip install -r mcp/requirements.txt

# Windows (PowerShell)
python -m venv $HOME\.fp-browser-venv
& "$HOME\.fp-browser-venv\Scripts\pip.exe" install -r mcp\requirements.txt
```

提供的 8 个 MCP 工具：

| 工具名 | 作用 |
| :--- | :--- |
| `fp_list_envs` | 查看已授权的环境列表、标签、空闲状态和当前标签页（支持 `tag` 过滤） |
| `fp_claim_env` | 锁定指定环境（或按 `tags` 自动挑一个空闲环境），未启动时在后台拉起；传入书签 `tab_resume` 可在脚本退出或重启后精确找回原标签页 |
| `fp_observe` | 获取当前页面状态头、可交互元素列表（`@eN`）及可选离屏编号截图（`compact` / `som` / `raw`） |
| `fp_act` | 执行单步或批量操作；默认返回轻量回执。需要新元素引用时传 `observe_after: "compact"`，需要截图时显式传 `som` 或 `raw`。传 `include_timing: true` 返回分段耗时。 |
| `fp_verify_readonly` | 临时以只读租约抓一次页面快照，不改页面也不抢焦点 |
| `fp_request_handoff` | Agent 先在当前聊天通知用户；用户选择接管后才调用，隔离该工作区并返回接管序号 `seq`，不弹窗或发管理台主动提醒 |
| `fp_wait_handoff` | 用同一个 `seq` 等待人工完成。超时可继续等，不会重复发起或抢焦点；恢复后先观察新页面，不重放操作 |
| `fp_release_env` | 结束任务并释放环境锁 |

默认回执报告此批动作的执行和现有验证门禁，不等同于业务结果已经成功，也不生成新的元素引用。下一个独立批次若需要 `@eN`，先调用 `fp_observe`，或在本批显式要求 `observe_after: "compact"`。从页面采集到的验证状态仍会检查；不要在接管期间继续交互。计时默认关闭，打开后仅返回数字（毫秒）。`settle_ms` 是 `execution_ms` 的子集，计直接动作等待；导航内部等待计入执行耗时，网络传输和模型等待未计入。

纯 `scroll` 批次使用默认 `observe_after: "receipt"` 时，只要没有 `expect` 且未被中断，回执会直接附带 `[ROOT_SCROLL: x=... y=... CSS px]`（同时写入 `meta.root_scroll_css`），无需为了读取滚动位置改传 `compact`。该快路径跳过整页 DOM 快照，只读取布局滚动位置和完整无障碍树来检查验证门禁；证据不足时会自动退回完整回执。

用键盘导航时，可发送 `{"type":"press","key":"Tab"}` 或 `Shift+Tab`，并给 `fp_act` 传 `observe_after: "compact"`。紧凑视图的 `KEYBOARD_FOCUS: @eN` 标出本次观察中唯一能对应到可见引用的焦点。焦点不明确、不可见、在子框架或超出本次元素上限时显示 `unavailable`；不使用上次的焦点，也不自动点击或聚焦。轻量回执不变。

需要用键盘操作已经聚焦的普通按钮时，可发 `{"type":"activate_button","ref":"@e4","expect":{"accessible_text_contains":"设置已保存"}}`。只支持当前顶层页面已聚焦、已命名、启用的原生 `<button type="button">`，不包括提交按钮、链接和自绘控件。会按一次 Enter，然后检查新出现的结果；焦点不符或结果已存在则不发按键。需要跳过 Tab 时，可显式加 `"button_focus":"element"`：先按引用聚焦，再核对页面、按钮身份和真实焦点。焦点被抢走时不按 Enter，也不重试。结果未确认时先观察，不重发按键。

`compact` 同时回显 `ROOT_SCROLL`：顶层文档当前的横纵滚动位置，单位为 CSS 像素。这个值直接用已有的布局数据，不增加请求或截图。它不报告页内滚动框、iframe 或缩放后视觉视口的位置；浏览器未提供位置时显示 `unavailable`，不会误报为页面顶部。

批量动作会先检查每步的动作名和常见参数格式（例如坐标是否成对、按键名是否缺失），静态错误会在发送任何输入之前返回。运行时状态仍须逐步检查；已经完成的动作不回滚。

自己控制的页面可以给可聚焦的命名滚动区域加 `data-fp-scroll-panel`，或给支持键盘的菜单项加 `data-fp-menu-item`。聚焦后，`scroll_panel` 支持 `up/down/start/end`，`menu_key` 支持 `next/previous/first/last/close/activate`。例如：

```json
{"type":"scroll_panel","ref":"@e4","control_move":"down","expect":{"accessible_text_contains":"Notes scrolled inside panel"},"expect_timeout_ms":800}
```

动作只发送一次按键，核对焦点和新出现的可访问结果。滚动区域应由页面处理边界与内部滚动，不能用顶层 `ROOT_SCROLL` 判断滚动框是否移动。见[页内滚动和键盘菜单示例](tests/fixtures/checked_keyboard_controls.html)。

关闭弹出的测试标签页可用 `close_popup`。只有本次会话记录的弹出页才会关闭；否则返回 `closed_popup: false`，不会退回历史记录。明确接受退回上页时才用 `back_or_close_popup`。

如果动作批次中途断线并返回 `ACTION_OUTCOME_UNKNOWN`，当下那一步可能已经生效。先用 `fp_observe` 看实际结果，不要重跑整批。工具会标明断开时的步骤索引（从 0 开始），并且不会替你重发操作。

已有下一步所需的引用或坐标时，可以在一个 `fp_act` 批次里填写、点击并核对结果。给动作加 `expect`，通过后才会继续。`origin` 精确匹配 HTTP(S) 来源，`title_contains` 检查标题子串。页面提示可选用下列一种匹配方式。

- `accessible_text_equals` 对单个可访问名称去除首尾空白后完整匹配，区分大小写。状态和计数建议用它，避免「未保存」命中「保存」。
- `accessible_text_contains` 保留忽略大小写的子串匹配。两种文字条件不能同时使用。
- 可另外指定 `fail_if_accessible_text_equals`，必须搭配正向文字条件。若同一轮读取同时出现成功和失败提示，按失败处理，立即停止并返回 `checkpoint_failed`。

例如，在[离线验收页](tests/fixtures/workflow_acceptance.html)填写测试名称后，使用当前观察给出的保存按钮引用替换 `@e2`。

```json
{
  "type": "click", "ref": "@e2", "expect_timeout_ms": 3000,
  "expect": {"accessible_text_equals": "已保存 1 次", "fail_if_accessible_text_equals": "保存失败"}
}
```

普通动作默认只检查一次。`expect_timeout_ms`（0–8000）让客户端等待异步结果，只重新读取页面。`include_timing: true` 会在步骤的 `checkpoint.reads` 记录读取次数。检查读取标签页和无障碍信息，不注入脚本。超时、来源不符、对话框或检查期间切页都会中断后续步骤。检查成功只说明页面出现了匹配的名称，请选用能区分本次操作和历史结果的提示。

`OBSERVATION_PAGE_CHANGED` 表示观察时文档发生变化，请重新 `fp_observe` 获取引用。同一存活标签页内读到文档切换时，客户端会在重试预算内原地退避重读新文档，不重放任何输入；只有标签页或连接变化时才直接返回该错误。`POST_ACTION_OBSERVATION_FAILED` 表示执行后读取回执失败，先看 `details.executed_steps`、`verified_steps`（从 0 开始的已通过检查的步骤索引）和 `observation_error`，再观察当前页面。不要重放整批动作。观察重试不会刷新页面。

每次观察末尾以及 `POST_ACTION_OBSERVATION_FAILED` 的 `details.tab_resume` 都会给出当前标签页的稳定书签 `[TAB_RESUME: tab1_<32位十六进制>]`（仅由网关来源、工作区、浏览器实例和标签 ID 计算，不含 URL、标题、网关令牌或租约）。脚本退出或 MCP 进程重启后，可用 `fp_claim_env(env_id="env-01", tab_resume="tab1_...")` 精确认回同一标签页，要求显式 `env_id` 且为排他的非临时租约。书签失配、标签已关闭或页面无法确认时返回 `409 TAB_RESUME_NOT_FOUND`，并自动释放本次新领租约，不会静默回退到默认标签；恢复的会话也不会继承前任的 `close_popup` 关闭权限。不传 `tab_resume` 重新 `fp_claim_env` 或调用 `fp_release_env` 后，才恢复正常默认标签选择。

对普通文本框，`text_mode: "insert"` 可以一次插入可打印文本；依赖逐键事件或快捷键的控件继续使用默认行为。普通文本框已有新鲜的 `ref` 时，可同时传 `focus_mode: "element"`：客户端直接聚焦，并确认该元素确实获得焦点后才输入，不会补做一次鼠标点击。只支持顶层页面可编辑的文本框；焦点被页面抢走时停止，不把内容写进别的字段。需要先点开或依赖鼠标事件的控件继续用默认 `pointer`。

常用鼠标动作：在点击上加 `"modifiers":["Shift"]`（也支持 `Alt`、`Control`、`Meta`）；`middle_click` 触发中键；`triple_click` 可在可选文本上使用 Chromium 的三击选择。滚轮可传 `delta_x` 或 `delta_y` 按 CSS 像素指定方向与距离，另一轴默认 0；默认每次发送一个 wheel 事件。`wheel_steps` 仅用于 `scroll`，接受整数 `1–3`、默认 `1`，把同一总增量拆成多个事件以兼容需要连续滚轮事件的页面，不会重复完整距离。对最新观察中有引用的局部滚动区域传 `ref`；可识别时元素状态会显示 `[scroll-y=当前/最大]`（CSS px），未显示不代表它一定不可滚动；`ROOT_SCROLL` 只表示顶层文档。浏览器外的系统对话框和桌面不在网页动作范围内。见[鼠标操作覆盖表](docs/mouse-coverage.md)。

`[PAGE_STATUS]` 仅回显无障碍树识别到的状态、警报或 live region 文本（最多 5 条、每条 160 字符；仅在无合规拦截和对话框时显示）；它不是页面正文摘要。`fp_observe` 的 `full_ax: true` 最多附加 40 个去重的可访问名称，可能包括屏幕外文字，也不代表完整 DOM。`fp_act` 只有在 `observe_after` 为 `compact`、`som` 或 `raw` 时才返回这份摘要；默认 `receipt` 和 `none` 不返回。

普通 HTML 横向范围滑块可用 `drag_slider`，例如 `{"type":"drag_slider","ref":"@e4","from_percent":20,"to_percent":75}`。百分比是滑轨从左到右的位置，不是精确值；需要核对实际结果时回读页面或加 `expect`。要求滑块完整可见、能通过命中检查；不做任意坐标拖拽、跨控件拖放或验证码操作。

卡片可以用 `drag_to` 从一个可见元素拖到另一个，例如
`{"type":"drag_to","ref":"@e4","target_ref":"@e9","expect":{"accessible_text_contains":"已移入完成列"}}`。
应用在可被无障碍观察找到的拖动源和落点上分别声明 `data-fp-drag-source`、`data-fp-drop-target`。两端必须属于同一顶层页面，且中心可命中。该动作发送指针事件，适用于由 pointer/mouse 事件驱动的应用内拖放；不合成 HTML5 DataTransfer，不支持桌面文件、跨窗口或未声明的目标。请让页面在落点接受时更新可访问状态，供 `expect` 核对；失败不会自动重放。 可以打开[卡片拖放测试页](tests/fixtures/pointer_drag_board.html)试用。如果不方便拖动，示例也提供等效的「Move card to Done」按钮，可用键盘操作并核对同一个结果。

`drag_to` 还可在同一 `sort-group` 中重排普通有序或无序列表项：两端须是最新观察得到的、具名且启用的同组 `li` 引用，列表项需由页面声明可抓取（`cursor: grab`），并用文字 `expect` 核对新的顺序。例如将「水泵房」移到「空调机房」前，可用两项各自的最新 `@eN` 替换下面的引用：

```json
{"type":"drag_to","ref":"@e4","target_ref":"@e9","expect":{"accessible_text_equals":"水泵房 → 空调机房 → 配电室"}}
```

这不是任意列表或坐标拖动；不支持跨组、原生 `draggable`/HTML5 `DataTransfer`、跨框架、跨窗口或桌面拖放。此路径与上面要求 `data-fp-drag-source` / `data-fp-drop-target` 的标记控件拖放分开。

网关地址读取优先级：`FP_BROWSER_CDP_URL` -> `BROWSER_CDP_URL` -> `~/.hermes/config.yaml` 里的 `browser.cdp_url`。配套的助手操作说明在 [`skills/remote-shared-browser/SKILL.md`](skills/remote-shared-browser/SKILL.md)，复制到对应客户端的技能目录即可。

MCP 客户端默认直连网关。如果运行 MCP 的主机要通过系统代理访问网关，设置 `FP_BROWSER_PROXY_MODE=env`（HTTP 和 WebSocket 均读取各自标准代理环境变量及 `NO_PROXY`，详见客户端库支持的代理类型）。这只影响 MCP 到网关的流量，不改变被控浏览器访问网站的网络配置。`FP_BROWSER_PROXY_MODE=direct` 明确关闭 MCP 代理。两种模式都不会跟随网关重定向；请配置最终 HTTPS 网关地址。

自有布局画板还可指定[画板内部的任意空白落点](docs/mouse-coverage.md#自有布局画板内自由落点)，不需要为每个落点单独设置控件。

可在空白测试工作区用 `python scripts/bench_mcp_clicks.py --env-id <测试工作区> --samples 30` 做端到端基准。脚本走真正的 MCP 入口，自建离线按钮页，核对最终点击次数，测完关闭测试页并释放租约。输出中位数、P95 和分段耗时。加 `--mode compact` 测带元素引用的观察模式；元资料与浏览器的只读快照会并行读取，轻量回执仍不请求这份额外资料。加 `--checkpoint` 逐次核对按钮计数；同时加 `--mode none` 则不抓额外回执，以便单独比较检查点耗时。测试不包含模型推理时间。


**浏览器宿主机运行 MCP（可选）**：如果 MCP 客户端也能在浏览器宿主机启动 stdio 进程，让它执行下面的入口。Windows 启动器会把标准输入、输出、错误流和退出码传给调用方，Linux 和 macOS 继续使用进程替换。它只连接现有的回环网关（默认 `127.0.0.1:9224`），不开放新端口、不绕过令牌或租约，也不改浏览器访问外网的路径。请通过进程环境提供现有网关的 `CDP_TOKEN`，不要把值写进命令或日志。

```bash
python scripts/mcp_local.py --gateway-port 9224
# 同机延迟对照：只指定可丢弃的测试工作区
python scripts/mcp_local.py --gateway-port 9224 --benchmark-env env-test --samples 30
# 远程对照也用相同参数：--samples 30 --checkpoint --mode none
```

<details>
<summary>Hermes / Claude Code / Codex / Cursor 挂载配置示例</summary>

**Hermes**（`~/.hermes/config.yaml`）：
```yaml
browser:
  cdp_url: "https://cdp.example.com/your-cdp-token"

mcp_servers:
  fp_browser:
    command: "/home/your-user/.fp-browser-venv/bin/python"
    args: ["/path/to/agent-fingerprint-browser/mcp/fp_browser_mcp.py"]
    env:
      FP_AGENT_OWNER: "hermes-main"
```

**Claude Code**：
```bash
claude mcp add --transport stdio fp-browser \
  --env FP_BROWSER_CDP_URL="https://cdp.example.com/your-cdp-token" \
  -- ~/.fp-browser-venv/bin/python /path/to/agent-fingerprint-browser/mcp/fp_browser_mcp.py
```

**Codex**（`~/.codex/config.toml`）：
```toml
[mcp_servers.fp_browser]
command = "/Users/your-user/.fp-browser-venv/bin/python"
args = ["/path/to/agent-fingerprint-browser/mcp/fp_browser_mcp.py"]

[mcp_servers.fp_browser.env]
FP_BROWSER_CDP_URL = "https://cdp.example.com/your-cdp-token"
FP_AGENT_OWNER = "codex-cli"
```

**Cursor**（`~/.cursor/mcp.json`）：
```json
{
  "mcpServers": {
    "fp-browser": {
      "command": "/Users/your-user/.fp-browser-venv/bin/python",
      "args": ["/path/to/agent-fingerprint-browser/mcp/fp_browser_mcp.py"],
      "env": {
        "FP_BROWSER_CDP_URL": "https://cdp.example.com/your-cdp-token",
        "FP_AGENT_OWNER": "cursor-agent"
      }
    }
  }
}
```

Windows 下将 `command` 替换为 `C:\\Users\\your-user\\.fp-browser-venv\\Scripts\\python.exe`。

</details>

<details>
<summary>受控 CDP 网关 HTTP / WebSocket 接口参考</summary>

除 `/healthz` 外，所有接口均以 `/<CDP_TOKEN>` 为前缀（无 Token 或错误 Token 返回 `403`）：

| 方法与路径 | 说明 |
| :--- | :--- |
| `GET /healthz` | 健康检查 |
| `GET /<CDP_TOKEN>/profiles[?tag=...]` | 列出已开启授权的环境及状态 |
| `GET /<CDP_TOKEN>/profiles/<env_id>` | 查看单个环境详情、窗口几何与接管状态 |
| `POST /<CDP_TOKEN>/profiles/claim` | 按可选 `tags` 从空闲环境中申领一个租约 |
| `POST /<CDP_TOKEN>/profiles/<env_id>/claim` | 申领指定环境的 `exclusive` 或 `readonly` 租约（支持 `Idempotency-Key`） |
| `POST /<CDP_TOKEN>/profiles/<env_id>/renew` | 续期租约（默认 120s，上限 1800s） |
| `POST /<CDP_TOKEN>/profiles/<env_id>/release` | 释放租约 |
| `POST /<CDP_TOKEN>/profiles/<env_id>/handoff` | 触发人工接管挂起并断开自动化 WS（`4423`） |
| `GET /<CDP_TOKEN>/profiles/<env_id>/wait-resume` | 长轮询等待人工在 Web 管理台点击“完成接管”恢复（网关不提供 Agent 侧 `resume` 接口，仅限人类操作解除挂起） |
| `WSS /<CDP_TOKEN>/l/<lease_id>/p/<env_id>/devtools/browser/...` | 带租约约束的 CDP WebSocket 入口 |

常见状态码：`403 / 4403` 未开启授权或被撤权，`409 / 4409` 环境已被占用，`423 / 4423` 正在人工接管、租约过期或存在隐式写连接占用；`readonly` 模式下调用任何非白名单写方法会被网关直接拒绝。

</details>

---

## 目录结构

```text
.
├── .github/workflows/tests.yml          # CI 回归测试工作流
├── docs/assets/                         # README 海报、社交封面与界面截图
├── server/
│   ├── Dockerfile                       # fp-browser 镜像（Apostate 155 + xrdp H.264 + sing-box + Locales + Fonts）
│   ├── entrypoint.sh                    # 精简启动编排脚本（Xorg / xrdp / noVNC / 非 root 权限 / 自定义字体挂入）
│   ├── novnc_assets/                    # 独立抽离的 noVNC UI 样式、SSO 状态机 JS 与 HTML 补丁脚本
│   ├── desktop_assets/                  # 独立抽离的 xrdp / Openbox / tint2 配置文件
│   ├── fp_manager.py                    # 多环境管理守护进程薄入口与兼容外观层
│   ├── fp_manager_pkg/                  # 模块化管理后端（配置/代理/环境/内核适配/租约/HTTP/静态前端）
│   │   ├── browser_engine.py            # 可插拔 Chromium 内核适配器（Apostate 155 / Adryfish 150）
│   │   └── static/                      # 独立抽离的控制台 HTML/CSS/JS 与 /fp-check 页面
│   ├── fp_decor.py                      # X11 彩色边框与顶部状态条
│   ├── compose.yaml                     # Docker Compose 编排
│   └── gateway/
│       ├── Dockerfile                   # fp-gateway 镜像
│       ├── app.py                       # CDP 网关薄入口与兼容外观层
│       └── gateway_pkg/                 # 模块化网关（配置/SSRF 安全校验/只读清洗/Manager 客户端/代理/路由）
├── mcp/
│   ├── fp_browser_mcp.py                # 标准 stdio MCP Server
│   ├── fp_harness_core.py               # 原生 CDP 调度薄入口与兼容外观层
│   ├── fp_harness_pkg/                  # 模块化 CDP 执行核（会话/输入分发/DOM+AX 观测/Pillow SoM/租约）
│   └── requirements.txt
├── skills/remote-shared-browser/
│   └── SKILL.md                         # 配套 AI 助手使用规范
├── tests/
│   ├── test_security_and_concurrency.py # 鉴权、代理回滚、指纹配置、隔离与并发竞态回归套件
│   └── test_fp_manager_modular_architecture.py # 模块化 DAG、体量门禁、资产校验与内核适配器测试
├── .env.example
├── LICENSE
└── README.md
```

---

## 运行测试

在仓库根目录使用 Python 3.12，无需设置 `PYTHONPATH`。Windows 和 Linux 使用相同的命令。

```bash
python -m pip install -r mcp/requirements.txt "pytest>=7"
python -m pytest -q -rs
```

默认跳过依赖实机的测试。设置 `FP_TEST_CHROME` 为 Edge 或 Chromium 可执行文件路径即可运行实机用例。详见[离线协同验收和性能复测](docs/keyboard-workflow-candidate.md)。

测试覆盖登录鉴权与 CSRF/XSS 防护、内部令牌隔离、代理热切换与回滚、Apostate 155 与 Adryfish 150 双内核适配、语言/字体/DPR/窗口尺寸配置、noVNC SSO 状态机、模块化无环依赖护栏以及多连接并发租约锁等完整回归用例。

---

## License

本项目自身源码采用 [MIT](LICENSE) 协议开源。Docker 构建阶段默认下载运行的外部预编译浏览器二进制（[heretic-tech/apostate](https://github.com/heretic-tech/apostate)）遵循其上游 GPL-3.0 协议，你也可以通过 `FP_BROWSER_ENGINE` 与 `FP_URL` 构建参数替换为任意自有或第三方 Chromium 兼容内核。
