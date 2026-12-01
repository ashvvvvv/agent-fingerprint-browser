<div align="center">

# Agent Fingerprint Browser

**面向多智能体并发协作（Multi-Agent Swarm）与人类同屏运维的持久化指纹浏览器基础设施**

让多个 AI Agent 与人类操作员安全共享同一套多工作区持久化浏览器——**零脚本注入、不抢焦点、不串号、遇到验证码与 2FA 自动红框请人接力**。

[![Chromium](https://img.shields.io/badge/Fingerprint--Chromium-150.0.7871-2563eb?style=flat-square)](https://github.com/adryfish/fingerprint-chromium)
[![MCP](https://img.shields.io/badge/MCP-JSON--RPC%202.0%20stdio-10b981?style=flat-square)](#ai-agent--mcp-快速接入)
[![Proxy](https://img.shields.io/badge/sing--box-v1.14.4%20Multi--Protocol-7c3aed?style=flat-square)](#内置多协议独立代理与无损回滚)
[![Security](https://img.shields.io/badge/Security-Fail--Closed%20%2B%20ReadOnly%20Sandbox-dc2626?style=flat-square)](#纵深安全与合规人工接力)
[![Tests](https://img.shields.io/badge/Regression%20Tests-20%20Asyncio%20Suites-0f172a?style=flat-square)](#自动化回归测试)
[![License: MIT](https://img.shields.io/badge/License-MIT-f59e0b?style=flat-square)](LICENSE)

[为什么需要它](#为什么选择-agent-fingerprint-browser) · [核心亮点](#核心能力全景) · [系统架构](#系统架构) · [5 分钟部署](#5-分钟-docker-compose-快速部署) · [多协议代理](#内置多协议独立代理与无损回滚) · [MCP 接入](#ai-agent--mcp-快速接入) · [API 参考](#受控-cdp-网关-api-参考)

</div>

---

## 为什么选择 Agent Fingerprint Browser？

传统的浏览器自动化工具在真实多账号、多智能体生产场景中，往往面临“无头易风控、并发会撞车、人工难介入、登录态易丢失”四大痛点。本项目从零构建了一套**服务端持久化桌面容器 + 受控能力租约网关 + 零注入原生 CDP MCP 执行器**的一体化方案：

| 对比维度 | 普通 Headless Playwright / Puppeteer | 传统 GUI 指纹浏览器 | **Agent Fingerprint Browser** |
| :--- | :--- | :--- | :--- |
| **登录态与数据持久化** | 临时上下文，易失效 | 支持，但偏向纯人工操作 | **单容器多工作区持久化 Profile**，Cookie / Storage 跨重启留存 |
| **多 Agent 并发防撞车** | 无租约隔离，极易抢焦点、串标签 | 缺乏原生 Swarm 锁协议 | **工作区级能力租约（Capability Lease）** + `409` 排他锁 + 按标签池化领取 |
| **反检测与 DOM 痕迹** | 依赖注入脚本或高层封装，痕迹明显 | 依赖人工点击 | **零 DOM 注入原生 CDP** + 客户端 Pillow 离屏 `[N]` 视觉标注（Out-of-Band SoM） |
| **指纹与字体一致性** | 单一 Linux 容器特征，易暴露 | 支持，但大多商业闭源收费 | **开源原生方案**：OS 隔离字体库、12 种 UTF-8 Locale、DPR/窗口几何与媒体设备可控 |
| **独立网络出口** | 需外部手工配置代理链 | 仅限常见 HTTP / SOCKS5 | **内置 `sing-box` 全协议桥接**（VLESS Reality / Hy2 / TUIC / SS2022 / Trojan 等）+ 热切换自动回滚 |
| **验证码 / 2FA / 高风险审批** | 僵死报错或违规尝试绕过 | 无法与 Agent 协议联动 | **合规人工接力（HITL）**：一键红框置顶 + `4423` 断流防窥，人工完成后无缝续跑 |

---

## 核心能力全景

### 1. 原生级多维度工作区指纹隔离
- **独立持久化工作区**：`fp_manager.py` 作为轻量管理守护进程，在单容器内托管 `env-01` 至 `env-N` 多个独立浏览器进程。每个工作区拥有独立的 Profile 目录、指纹 Seed、操作系统平台（`windows` / `macos` / `linux`）、时区与代理出口，单窗口关闭或异常互不影响。
- **语言、Locale 与按 OS 隔离的字体栈**：镜像内置 12 种常见 UTF-8 系统 Locale（对非常规 Locale 自动回退 `C.UTF-8`）及 58 族字体；通过按 OS 生成独立 `FONTCONFIG_FILE`，确保 Windows 工作区准确匹配常见 Windows 字体族、macOS 工作区严格屏蔽 `Calibri` / `Cambria` 等 Windows 特征字体泄露。
- **真实视觉几何与媒体外设控制**：支持每工作区独立配置原生 DPR 缩放（`1.0` / `1.25` / `1.5`）、基于真实 `SCREEN_SIZE` / X11 可用区域的窗口尺寸（含超限自动反馈），以及可配置的媒体设备模式（`fake` / `none` / `real`），并内置 `/fp-check` 实时指纹核验页。

### 2. 人机同屏防抢焦点与全站统一登录
- **零焦点干扰 + 穿透式彩色边框**：常驻 `Xorg :99` + 定制 `Openbox` 禁用后台新窗口抢夺焦点；`fp_decor.py` 基于 `XFixesSetWindowShapeRegion` 绘制 `3px` 鼠标穿透彩色边框与顶部状态铭牌——空闲态展示工作区名，AI 作业态显示 `[AI · <owner>]`，人工接管态切换 `#DC2626` 红框并显示 `[待人工 · <原因>]`。
- **后台全速渲染**：强制开启 `--disable-backgrounding-occluded-windows` 与 `--disable-renderer-backgrounding`，即使窗口在底层被遮挡，多个后台工作区仍保持满帧渲染、截图与自动化响应。
- **双通道低延迟远程桌面 + 24h SSO**：内置 `xrdp`（`[MS-RDPEGFX]` H.264 硬/软自适应编码）与可选 `TigerVNC + noVNC` Web 桌面；搭配 Caddy `forward_auth` 对接控制台 `/api/auth/verify`，实现“**一次登录，24 小时内远程桌面与控制台免二次输密**”，退出登录瞬间主动切断所有存量 VNC 会话。

### 3. 标签驱动的多 Agent Swarm 调度
- **端到端工作区标签（Tags）**：管理员可在 Web 控制台为工作区自由打标（如业务线、地区、账号组），支持常用标签一键点选及右侧栏多选 `AND / OR` 组合筛选。
- **Agent 自动发现与原子抢占**：AI 智能体可通过 `fp_list_envs(tag="...")` 按标签精准检索工作区，或调用 `fp_claim_env(env_id="auto", tags=[...])` 从空闲池原子申领匹配的工作区；内置 `120s` 滑动 TTL 续期、`Idempotency-Key` 幂等防重与冷启动 TOCTOU 二次鉴权，彻底杜绝多子智能体（Subagents）并发碰撞。

### 4. 零 DOM 注入原生 CDP + 离屏视觉标注（Out-of-Band SoM）
- **纯原生 CDP 协议通信**：`mcp/fp_harness_core.py` 直接对接原生 CDP WebSocket，不依赖 Playwright / Puppeteer，不向页面注入 `Runtime.evaluate` / `Page.addScriptToEvaluateOnNewDocument` 脚本。
- **单 RTT 快照与离屏 Pillow 标注**：并发采集布局指标、完整无障碍树（AXTree）、DOM 快照（自动剔除被遮挡元素）与原始 PNG 截图，在客户端内存中通过 Pillow 绘制四角防碰撞 `[N]` 视觉标签，与文本引用 `@eN` 严格同号，网页端零 DOM 痕迹。
- **三层显式定位 + 批量动作熔断 + 网络抖动自愈**：支持语义引用 `ref="@eN"`、视觉序号 `mark=N` 及强制声明坐标系（`norm_1000` / `image_px` / `viewport_css`）的具名坐标；单次 `fp_act` 可批量下发多步表单/点击动作，遇到跳转、弹窗或新标签页自动熔断并返回新快照；遇到代理瞬断或 `502/503/504` 自动指数退避重试（`1.2s -> 2.5s -> 4.0s`）。

### 5. 硬件级只读巡检沙箱与合规人工接力（HITL）
- **独立只读验收通道（`mode="readonly"`）**：`fp_verify_readonly` 自动申请短期只读租约，网关在 HTTP 与 WebSocket 双层实施严格白名单，仅放行布局、无障碍树、DOM 快照与截屏，硬性拦截 `Runtime.*`、`Input.*`、`Page.navigate`、`Target.createTarget`、`Network.getCookies` 等一切写操作与敏感数据读取。
- **人工接管期断流防窥**：识别到 CAPTCHA / Turnstile、2FA / OTP、登录失效或高风险确认操作时，Agent 调用 `fp_request_handoff` 暂停自动化并红框置顶窗口，网关立即以 `4423` 关闭自动化连接，挂起期间拦截一切读写与截屏（返回 `423 ENV_HANDOFF_PENDING`），避免密码与验证码输入画面泄露；人工点击“完成接管”后 Agent 即可无缝恢复。

---

## 系统架构

```mermaid
flowchart LR
    subgraph Clients["AI 客户端层 (Linux / macOS / Windows)"]
        Agent["Hermes / Claude Code / Codex / Cursor"]
        MCP["fp_browser_mcp.py (原生 CDP + Pillow 离屏标注)"]
        Agent <-->|"JSON-RPC 2.0 stdio"| MCP
    end

    subgraph Human["人工协同层"]
        Operator["人类操作员"]
    end

    subgraph Server["服务端容器组 (共享网络命名空间)"]
        GW["fp-gateway (:9224 租约锁与只读白名单)"]
        MGR["fp_manager.py (:9300 多环境编排与 Web 控制台)"]
        DECOR["Xorg :99 + Openbox + fp_decor.py (穿透式彩色边框)"]
        SB["sing-box (每工作区独立本地 HTTP 代理中继)"]
        ENV1["env-01 (默认持久化工作区)"]
        ENV2["env-02 .. env-N (隔离扩展工作区)"]

        GW <-->|"X-Internal-Token 租约校验与状态同步"| MGR
        GW <-->|"受控 CDP WebSocket 转发"| ENV1
        GW <-->|"受控 CDP WebSocket 转发"| ENV2
        MGR -->|"进程托管与原子回滚"| SB
        MGR -->|"生命周期管理"| ENV1
        MGR -->|"生命周期管理"| ENV2
        SB -->|"127.0.0.1:relay_port"| ENV2
        DECOR -.->|"XFixes 鼠标穿透外框"| ENV1
        DECOR -.->|"XFixes 鼠标穿透外框"| ENV2
    end

    MCP <-->|"HTTPS / WSS (Token + Lease)"| GW
    Operator <-->|"H.264 RDP (:53389) / Web noVNC (:6081)"| DECOR
    Operator <-->|"SSR 管理控制台 & /fp-check (:9300)"| MGR
```

### 典型多智能体协同流程
1. **按标签发现**：主控 Agent 调用 `fp_list_envs(tag="ops")` 发现空闲工作区，将不同 `env_id` 分配给多个并行子智能体。
2. **独占作业**：各子智能体调用 `fp_claim_env` 持锁 -> `fp_observe(mode="som")` / `fp_act` 批量交互 -> 任务完成调用 `fp_release_env`。
3. **独立只读验收**：验收智能体随时调用 `fp_verify_readonly(env_id=..., mode="som")` 获取硬件级只读视觉快照，不干扰主窗口焦点。
4. **遇障无缝交接**：若触发登录过期、2FA 或人机验证，Agent 调用 `fp_request_handoff` 挂起并通知操作员；操作员通过 Web noVNC / RDP 完成操作并点击“完成接管”，Agent 自动继续。

---

## 5 分钟 Docker Compose 快速部署

### 1. 环境要求
- Linux 宿主机（推荐 Debian 12+ / Ubuntu 22.04+，`x86_64` 架构）
- Docker Engine 24.0+ 与 Docker Compose v2

### 2. 初始化配置

```bash
git clone https://github.com/ashvvvvv/agent-fingerprint-browser.git
cd agent-fingerprint-browser
cp .env.example server/.env
```

使用 OpenSSL 生成高强度随机令牌并写入 `server/.env`：

```bash
openssl rand -hex 24   # 填入 CDP_TOKEN
openssl rand -hex 32   # 填入 MANAGER_INTERNAL_TOKEN
```

关键环境变量说明（完整列表见 [`.env.example`](.env.example)）：

| 变量名 | 必填 | 默认值 / 示例 | 说明 |
| :--- | :---: | :--- | :--- |
| `CDP_TOKEN` | 是 | 48 位随机十六进制串 | 受控 CDP 网关路径鉴权密钥（缺失时网关强制拒绝启动） |
| `ADMIN_PASSWORD` | 是 | 高强度管理员密码 | Web 控制台（`:9300`）管理员密码（异步 PBKDF2 校验 + 失败限速） |
| `MANAGER_INTERNAL_TOKEN` | 是 | 64 位随机十六进制串 | 容器内部 `X-Internal-Token` 鉴权密钥，与外网 `CDP_TOKEN` 严格隔离 |
| `ENABLE_NOVNC` | 否 | `true` | 是否开启 Web noVNC 通道；设为 `false` 时仅启用 `xrdp` 与控制台 |
| `VNC_PASSWORD` | 条件必填 | 高强度自定义密码 | `ENABLE_NOVNC=true` 时必填，强制 `VncAuth`（缺失即中止启动，绝不回退无密） |
| `RDP_USER` / `RDP_PASSWORD` | 是 | `admin` / 强口令 | H.264 RDP 远程桌面登录凭据 |
| `PUBLIC_GATEWAY_URL` | 否 | `https://cdp.example.com` | 网关公网 HTTPS 地址（用于控制台展示） |
| `PUBLIC_WS_BASE` | 否 | `wss://cdp.example.com` | 网关公网 WSS 地址（用于重写 `/json/version` 调试地址） |
| `FP_SEED` / `FP_PLATFORM` | 否 | `10042001` / `windows` | 默认工作区 `env-01` 初始种子与平台（`windows` / `macos` / `linux`） |
| `FP_LANG` / `FP_TIMEZONE` | 否 | `en-US` / `UTC` | 默认工作区语言与时区 |
| `SCREEN_SIZE` | 否 | `1920,1080` | 虚拟桌面分辨率（宽,高），工作区窗口尺寸自动据此计算可用区 |

### 3. 启动服务

```bash
cd server
docker compose up -d --build
```

> [!IMPORTANT]
> `fp-gateway` 通过 `network_mode: service:fp-browser` 与主容器共享网络命名空间以实现零延迟回环转发。后续若重建 `fp-browser`，请执行 `docker compose up -d --build --force-recreate` 同步重建两个容器。

### 4. 端口映射与 Caddy 全站 SSO 反向代理参考

| 宿主机默认映射 | 容器端口 | 服务说明 | 暴露建议 |
| :--- | :---: | :--- | :--- |
| `0.0.0.0:53389` | `3389/tcp` | `xrdp` H.264 低延迟远程桌面 | 按需开放，建议配合防火墙源 IP 白名单与强口令 |
| `127.0.0.1:6081` | `6080/tcp` | Web `noVNC` 远程桌面通道 | 仅绑本机，经 Caddy `forward_auth` 复用控制台统一一次登录 |
| `127.0.0.1:9300` | `9300/tcp` | SSR Web 控制台 & `/fp-check` | 仅绑本机，经 Caddy 挂载 HTTPS（`/panel/*`）作为统一登录入口 |
| `127.0.0.1:9224` | `9224/tcp` | `fp-gateway` 受控 CDP 网关 | 经 Caddy / Nginx 反代为独立 HTTPS / WSS 域名 |

<details>
<summary>展开查看生产环境 Caddyfile 全站 24h SSO 配置示例</summary>

```caddyfile
browser.example.com {
    encode zstd gzip
    redir /panel /panel/ 308
    handle_path /panel/* {
        reverse_proxy 127.0.0.1:9300
    }
    handle {
        forward_auth 127.0.0.1:9300 {
            uri /api/auth/verify?next={uri}
        }
        @novnc_static path /app/* /core/* /vendor/* /fp-ui.css /fp-sso.js /fp-favicon.svg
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

> 说明：该配置下未登录访问 `/` 会自动跳转 `/panel/?next=/`，未登录 `/websockify` 直接返回 `401`；一次登录后 24 小时滑动续期，访问远程桌面与控制台免二次输密，底层 VNC 仍强制 `VncAuth`（标准 RFB `VncAuth` 仅校验前 8 字符，作为 `-localhost yes` 纵深防线，外网全长强口令鉴权由 `ADMIN_PASSWORD` + `forward_auth` 保障）。

</details>

---

## 内置多协议独立代理与无损回滚

在 Web 控制台（或远程桌面快捷键 `Ctrl+Alt+M`）编辑任意工作区时，直接粘贴单条节点 URI 即可。`fp_manager.py` 内置静态编译 `sing-box v1.14.4`，为每个启用代理的工作区分配独立本机回环监听端口，并配合 Chromium `--host-resolver-rules="MAP * ~NOTFOUND , EXCLUDE 127.0.0.1"` 杜绝本地 DNS 泄露。

| 协议类别 | URI 协议头 | 支持特性 | 占位格式示例 |
| :--- | :--- | :--- | :--- |
| **Shadowsocks** | `ss://` | AEAD（`aes-128/192/256-gcm`、`chacha20-ietf-poly1305` 等），兼容 SIP002 / Legacy Base64 | `ss://aes-256-gcm:<PASSWORD>@proxy.example.com:8388#node` |
| **Shadowsocks 2022** | `ss://` | `2022-blake3-aes-128/256-gcm`、`2022-blake3-chacha20-poly1305` | `ss://2022-blake3-aes-256-gcm:<BASE64_KEY>@proxy.example.com:8389#ss2022` |
| **VLESS** | `vless://` | Reality（`pbk`/`sid`/`fp`）、TLS、XTLS Vision（`flow=xtls-rprx-vision`）、WS / gRPC / TCP | `vless://<UUID>@proxy.example.com:443?security=reality&sni=www.example.com&fp=chrome&pbk=<KEY>&sid=<SID>&type=tcp&flow=xtls-rprx-vision#reality` |
| **VMess** | `vmess://` | 标准 `vmess://<base64-json>` 与 URL 参数格式，支持 TLS / WS / gRPC / TCP | `vmess://<BASE64_ENCODED_VMESS_JSON>` |
| **Trojan** | `trojan://` | TLS、自定义 SNI、WebSocket、gRPC 传输层 | `trojan://<PASSWORD>@proxy.example.com:443?security=tls&sni=proxy.example.com&type=ws&path=/ws#trojan` |
| **Hysteria 2** | `hy2://` / `hysteria2://` | QUIC、`sni`、`obfs=salamander`（`obfs-password`）、上下行带宽限制 | `hy2://<PASSWORD>@proxy.example.com:8443?sni=proxy.example.com&obfs=salamander&obfs-password=<OBFS_PW>#hy2` |
| **TUIC v5** | `tuic://` | `uuid:password`、`congestion_control`（`bbr`）、`alpn`、`udp_relay_mode` | `tuic://<UUID>:<PASSWORD>@proxy.example.com:8444?congestion_control=bbr&alpn=h3&sni=proxy.example.com#tuic` |
| **SOCKS** | `socks5://` / `socks5h://` / `socks4://` | 无认证与账密认证上游桥接 | `socks5://<USERNAME>:<PASSWORD>@198.51.100.10:1080` |
| **HTTP / HTTPS** | `http://` / `https://` | Basic Auth 账密认证与 TLS 上游中继 | `http://<USERNAME>:<PASSWORD>@198.51.100.10:8080` |

**事务级切换与无损回滚保障**：
- 提交变更前先执行全字段校验与 `sing-box check` 预检，任一错误原子拒绝。
- **代理 A -> 代理 B 热切换**：先在临时端口试启代理 B 成功后再切换至工作区固定中继端口；若失败立即自动回滚恢复原代理 A，绝不静默断网或跌落直连。
- **直连 <-> 代理平滑过渡**：运行中切换会保持当前网络连接不断流并标记 `needs_restart=true`；启用 `apply_immediately=true` 时先校验活跃租约（非 `force` 返回 `409 ENV_ACTIVE_LEASE`），若重启失败则自动完整回滚至旧快照。
- 运行时配置文件 `/tmp/fp-sb-<env_id>.json` 强制 `0600` 权限，所有 API 与 UI 仅返回 `<scheme>://***@<host>:<port>` 脱敏摘要。

---

## AI Agent / MCP 快速接入

`mcp/fp_browser_mcp.py` 采用标准 JSON-RPC 2.0 stdio MCP 协议（自适应换行分隔与 `Content-Length` 双帧格式，兼容协议版本 `2024-11-05` 至 `2026-07-28`），跨平台支持 Linux、macOS 与 Windows。

### 1. 安装客户端依赖（Python 3.10+）

```bash
# Linux / macOS
python3 -m venv ~/.fp-browser-venv
~/.fp-browser-venv/bin/pip install -r mcp/requirements.txt

# Windows (PowerShell)
python -m venv $HOME\.fp-browser-venv
& "$HOME\.fp-browser-venv\Scripts\pip.exe" install -r mcp\requirements.txt
```

### 2. 7 个核心 MCP 工具

| 工具名称 | 类型 | 功能说明 |
| :--- | :---: | :--- |
| `fp_list_envs` | 只读 | 列出授权工作区、`tags` 标签、边框色、运行状态、`availability`、活动标签页与接管状态；支持 `tag` 过滤 |
| `fp_claim_env` | 租约 | 申领指定 `env_id` 或 `"auto"`（支持 `tags: [...]` 过滤）独占租约，必要时后台静默启动不抢焦点 |
| `fp_observe` | 只读 | 单 RTT 采集 5 行 HUD 状态头、`@eN` 交互元素表及离屏标注截图（`compact` / `som` / `raw`） |
| `fp_act` | 交互 | 单步或批量执行原生动作（`click`/`fill`/`type`/`press`/`scroll`/`navigate`/`new_tab`/`switch_tab`/`back_or_close_popup` 等） |
| `fp_verify_readonly` | 只读 | 自动申请短期 `readonly` 租约采集硬件级只读快照，完成后立即释放租约 |
| `fp_request_handoff` | 协同 | 遇到验证码 / 2FA / 登录失效时挂起自动化、红框置顶请人接管，支持长轮询等待恢复 |
| `fp_release_env` | 租约 | 释放工作区租约并清理本地 CDP 会话 |

> 网关地址按优先级自动解析：`FP_BROWSER_CDP_URL` -> `BROWSER_CDP_URL` -> `~/.hermes/config.yaml` 中的 `browser.cdp_url`；所有返回给模型的输出均经过自动脱敏，绝不回显 Token 或原始 `lease_id`。

### 3. 主流 AI 客户端即抄即用配置

同时推荐将 [`skills/remote-shared-browser/SKILL.md`](skills/remote-shared-browser/SKILL.md) 放入对应客户端的 `skills/` 目录，让模型自动遵循三层定位、标签池调度与人工接力规范。

<details open>
<summary><b>Hermes Agent</b>（<code>~/.hermes/config.yaml</code>）</summary>

```bash
mkdir -p ~/.hermes/skills/remote-shared-browser
cp skills/remote-shared-browser/SKILL.md ~/.hermes/skills/remote-shared-browser/SKILL.md
```

```yaml
browser:
  cdp_url: "https://cdp.example.com/your-cdp-token"

mcp_servers:
  fp_browser:
    command: "/home/your-user/.fp-browser-venv/bin/python"
    args:
      - "/path/to/agent-fingerprint-browser/mcp/fp_browser_mcp.py"
    env:
      FP_AGENT_OWNER: "hermes-main"
```

</details>

<details>
<summary><b>Claude Code</b>（CLI 一键注册或 <code>.mcp.json</code>）</summary>

```bash
claude mcp add --transport stdio fp-browser \
  --env FP_BROWSER_CDP_URL="https://cdp.example.com/your-cdp-token" \
  -- ~/.fp-browser-venv/bin/python /path/to/agent-fingerprint-browser/mcp/fp_browser_mcp.py
```

```json
{
  "mcpServers": {
    "fp-browser": {
      "command": "/Users/your-user/.fp-browser-venv/bin/python",
      "args": ["/path/to/agent-fingerprint-browser/mcp/fp_browser_mcp.py"],
      "env": {
        "FP_BROWSER_CDP_URL": "https://cdp.example.com/your-cdp-token",
        "FP_AGENT_OWNER": "claude-code"
      }
    }
  }
}
```

</details>

<details>
<summary><b>Codex CLI</b>（<code>~/.codex/config.toml</code>）</summary>

```toml
[mcp_servers.fp_browser]
command = "/Users/your-user/.fp-browser-venv/bin/python"
args = ["/path/to/agent-fingerprint-browser/mcp/fp_browser_mcp.py"]

[mcp_servers.fp_browser.env]
FP_BROWSER_CDP_URL = "https://cdp.example.com/your-cdp-token"
FP_AGENT_OWNER = "codex-cli"
```

</details>

<details>
<summary><b>Cursor</b>（<code>~/.cursor/mcp.json</code>）</summary>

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

Windows 路径示例：`"command": "C:\\Users\\your-user\\.fp-browser-venv\\Scripts\\python.exe"`。

</details>

---

## 受控 CDP 网关 API 参考

<details>
<summary>展开查看完整 HTTP / WebSocket 端点、错误码与并发保障机制</summary>

所有受保护端点均以 `/<CDP_TOKEN>` 作为路径前缀鉴权（无 Token 或错误 Token 统一返回 `404`）：

| 方法与路径 | 用途说明 |
| :--- | :--- |
| `GET /healthz` | 网关健康检查（零敏感信息暴露） |
| `GET /<CDP_TOKEN>/profiles[?tag=...]` | 列出授权工作区运行态、标签、`availability`、活动标签页与脱敏租约摘要 |
| `GET /<CDP_TOKEN>/profiles/<env_id>` | 获取单个授权工作区详细信息、视口、窗口坐标与接管状态 |
| `POST /<CDP_TOKEN>/profiles/claim` | 从空闲池按可选 `tags` 原子申领一个 `availability="free"` 的授权工作区 |
| `POST /<CDP_TOKEN>/profiles/<env_id>/claim` | 对指定工作区申领 `exclusive` 或 `readonly` 租约（支持 `Idempotency-Key` 120s 幂等防重） |
| `POST /<CDP_TOKEN>/profiles/<env_id>/renew` | 续期租约 TTL（默认 `120s`，上限 `1800s`） |
| `POST /<CDP_TOKEN>/profiles/<env_id>/release` | 主动释放租约 |
| `POST /<CDP_TOKEN>/profiles/<env_id>/handoff` | 挂起自动化、红框置顶聚焦并 `4423` 断开存量自动化连接 |
| `GET /<CDP_TOKEN>/profiles/<env_id>/wait-resume` | 长轮询等待人工完成接管（期间不消耗模型 Token） |
| `POST /<CDP_TOKEN>/profiles/<env_id>/resume` | 解除人工接管挂起并恢复自动化访问 |
| `WSS /<CDP_TOKEN>/l/<lease_id>/p/<env_id>/devtools/browser/...` | 绑定能力租约的受控 CDP 多路复用 WebSocket 通道 |

**状态码与实时断流语义**：
- `403` / WS `4403`：工作区未启用 `agent_enabled` 或运行中被撤权。
- `409` / WS `4409`：工作区已被其他 Agent 独占锁定（`ENV_LEASED`）或租约冲突。
- `423` / WS `4423`：处于人工接管防窥期（`ENV_HANDOFF_PENDING`）、租约失效（`LEASE_EXPIRED`）或存在并发隐式写连接占用（`ENV_BUSY_IMPLICIT`）。
- 只读沙箱拦截：在 `mode="readonly"` 下调用任意非白名单 CDP 方法，网关直接返回 JSON-RPC 错误并拒绝转发至 Chromium。

</details>

---

## 仓库目录结构

```text
.
├── .github/workflows/tests.yml          # GitHub Actions 自动化构建与回归测试 CI
├── server/                              # 服务端容器与网关源码
│   ├── Dockerfile                       # fp-browser 镜像（Chromium 150 + xrdp H.264 + sing-box + 12 Locales + 58 Fonts）
│   ├── entrypoint.sh                    # Xorg / xrdp / TigerVNC / noVNC / Openbox 启动编排
│   ├── fp_manager.py                    # 多工作区管理守护进程、SSR Web 控制台、/fp-check 与代理中继
│   ├── fp_decor.py                      # X11 鼠标穿透彩色外框与状态铭牌渲染进程
│   ├── compose.yaml                     # Docker Compose 双容器编排（fp-browser + fp-gateway）
│   └── gateway/
│       ├── Dockerfile                   # fp-gateway 轻量镜像
│       └── app.py                       # 受控 CDP 网关、Capability Lease 锁与只读方法白名单
├── mcp/                                 # 跨平台轻量 MCP 客户端执行器
│   ├── fp_browser_mcp.py                # 标准 JSON-RPC 2.0 stdio MCP Server
│   ├── fp_harness_core.py               # 原生 CDP 引擎、离屏 Pillow SoM 与退避重试核心
│   └── requirements.txt                 # 客户端 Python 依赖
├── skills/remote-shared-browser/
│   └── SKILL.md                         # 配套 AI 智能体操作规范与多工作区协同 Skill
├── tests/
│   └── test_security_and_concurrency.py # 20 项鉴权、代理回滚、指纹隔离与并发竞态回归测试
├── .env.example                         # 完整环境变量模板
├── LICENSE                              # MIT 开源协议
└── README.md                            # 项目文档
```

---

## 自动化回归测试

仓库内置基于真实 `asyncio` 同步原语（`Barrier` / `Event`）的 **20 项端到端自动化回归测试**（GitHub Actions 每次推送自动运行），覆盖：
- 管理端异步 PBKDF2 认证、登录限速、Strict Cookie 滑动续期、CSRF、退出即断 VNC 与 XSS 防护
- `X-Internal-Token` 内外鉴权隔离与浏览器子进程环境变量清洗
- 多协议 `sing-box` 代理状态机切换、预检回滚与活跃租约保护
- 11 类多智能体并发竞态（排他抢锁、池化只读上限、隐式写互斥、冷启动 TOCTOU、幂等键、同进程操作锁隔离）
- 跨平台语言 / Locale 回退、按 OS 字体隔离、DPR / 动态窗口尺寸裁切与媒体设备模式
- noVNC UTF-8 编码注入与前后端标签筛选闭环

```bash
pytest tests/test_security_and_concurrency.py -v
```

---

## 纵深安全与合规人工接力

1. **凭据零入库**：`.gitignore` 默认排除 `.env`、浏览器持久化 Profile 与备份文件；切勿将真实 `CDP_TOKEN`、管理密码或代理节点明文提交至代码库。
2. **模型上下文自动脱敏**：`fp_harness_core.py` 内置输出脱敏器，自动剥离含密钥的网关 URL 与原始 `lease_id`，避免在长对话日志中泄露凭据。
3. **严格遵守合规边界**：本项目定位于企业多工作区日常巡检、数据整理与人机协同运维。遇到人机验证挑战（CAPTCHA / Turnstile 等）、双因素认证（2FA / OTP）、登录态过期或资金/权限等高风险操作时，智能体必须调用 `fp_request_handoff` 交由人类操作员处理，严禁使用自动化手段绕过验证机制。

---

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
