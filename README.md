# 多智能体同屏持久化指纹浏览器与受控 CDP 网关 (Agent Fingerprint Browser)

面向多智能体并发协作（Multi-Agent Swarm）与人工同屏运维的持久化多工作区浏览器执行底座。

本项目将 **隔离化多环境指纹浏览器桌面容器（`fp-browser`）**、**受控能力租约与只读沙箱网关（`fp-gateway`）** 以及 **零 DOM 注入的原生轻量 MCP 执行器（`fp-browser-mcp`）** 整合为一套即插即用的工程化方案。人类操作员可通过低延迟 H.264 RDP 或 Web noVNC 随时查看并接管任意浏览器窗口；多个 AI 智能体则通过细粒度工作区租约并发执行巡检与交互任务，互不抢占焦点、互不串号污染。

---

## 核心架构与技术亮点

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
        GW["fp-gateway (:9224 受控租约锁与只读沙箱)"]
        MGR["fp_manager.py (:9300 多环境编排与代理中继)"]
        DECOR["Xorg :99 + Openbox + fp_decor.py (穿透式彩色标识)"]
        SB["sing-box (每环境独立本地 HTTP 代理桥接)"]
        ENV1["env-01 (默认持久化工作区)"]
        ENV2["env-02 .. env-N (扩展隔离工作区)"]

        GW <-->|"X-Internal-Token 租约校验 / 状态同步"| MGR
        GW <-->|"受控 CDP WebSocket 转发"| ENV1
        GW <-->|"受控 CDP WebSocket 转发"| ENV2
        MGR -->|"进程托管 / 无损回滚"| SB
        MGR -->|"生命周期管理"| ENV1
        MGR -->|"生命周期管理"| ENV2
        SB -->|"127.0.0.1:relay_port"| ENV2
        DECOR -.->|"XFixes 鼠标穿透外框"| ENV1
        DECOR -.->|"XFixes 鼠标穿透外框"| ENV2
    end

    MCP <-->|"HTTPS / WSS (Token + Lease)"| GW
    Operator <-->|"RDP H.264 (:53389) / Web noVNC (:6081)"| DECOR
    Operator <-->|"Web 多环境控制台 (:9300)"| MGR
```

### 1. 单容器多工作区进程隔离与后台全速渲染
- **独立持久化目录与指纹参数**：`fp_manager.py` 作为容器 PID 1 纯标准库守护进程，统一管理默认工作区 `env-01` 与任意数量的扩展工作区（`env-02`、`env-03` 等）。每个工作区拥有独立的 Profile 数据目录、Cookie/Storage、指纹 Seed、操作系统平台（`windows` / `macos` / `linux`）、语言、时区及独立网络代理出口。
- **单窗口故障隔离与后台保活**：关闭单个浏览器窗口仅退出对应子进程，不影响容器及其他工作区；启动前自动清理残留锁文件与异常退出标记。内置 `--disable-backgrounding-occluded-windows` 与 `--disable-renderer-backgrounding`，即使顶层窗口处于人工接管状态，下层后台工作区依然保持 100% 正常帧率渲染、截图与自动化执行。

### 2. 人机同屏防抢焦点与 X11 穿透式视觉标识
- **零焦点干扰**：常驻 24-bit `Xorg :99` 配合定制 `Openbox` 窗口策略（禁用新窗口自动抢夺活动焦点），后台智能体拉起工作区或打开新标签页均不会打断人类操作员正在输入的窗口。
- **XFixes 鼠标穿透彩色外框**：`fp_decor.py` 为每个工作区绘制专属 `3px` 彩色边框与顶部状态铭牌（空闲态显示环境名称，智能体运行态显示 `[AI · <owner>]` 或 `[巡检中]`，人工接管挂起态切换为 `#DC2626` 红色边框与 `[待人工 · <原因>]`）。装饰层通过 `XFixesSetWindowShapeRegion` 实现 100% 鼠标事件穿透，零网页 DOM 改动、零视口遮挡。
- **双通道低带宽远程桌面与 VNC Fail-Closed 门禁**：内置 `xrdp`（启用 `[MS-RDPEGFX]` H.264 低延迟编码与自适应码率控制）与可选 `TigerVNC + noVNC` Web 通道（通过 `ENABLE_NOVNC` 控制开关；启用时强制校验 `VNC_PASSWORD` 与 `VncAuth` 认证，缺失密码或密码文件生成失败立即中止启动，绝不回退无密码模式）。
- **管理端与内部服务双轨鉴权及全站单点登录**：Web 控制台（`:9300`）采用独立 `ADMIN_PASSWORD`（PBKDF2-HMAC-SHA256 恒定时间校验 + 登录失败速率限制防爆破）、`HttpOnly; SameSite=Strict` 会话 Cookie（24 小时服务端与浏览器同步滑动续期）与写操作强制 `X-CSRF-Token` 防护；反向代理通过 Caddy `forward_auth` 对接 `/api/auth/verify` 保护远程桌面 `/` 与 `/websockify`，退出登录时主动断开存量 `websockify` VNC 会话进程，并通过 `/api/auth/vnc-credential` 在浏览器内存中无痕完成 noVNC `VncAuth` 握手（零 URL/Storage 落盘；注：标准 RFB `VncAuth` 协议仅使用前 8 字符，作为 `-localhost yes` 纵深防线，全长高强度外网准入由 `ADMIN_PASSWORD` + `forward_auth` 保障），实现“一次登录、全站免二次输密”。容器远程桌面内点击任务栏通过一次性短效票据（`desktop-ticket`）完成免二次输密登录；内部组件（`fp-gateway`、`fp_decor.py`、任务栏探针）统一通过独立 `MANAGER_INTERNAL_TOKEN`（`X-Internal-Token` 请求头）鉴权，与外部 `CDP_TOKEN` 严格分离。

### 3. Swarm 能力租约锁（Capability Lease）与硬件级只读巡检沙箱
- **环境级授权开关（`agent_enabled`）**：每个工作区可在控制台独立开启或关闭智能体访问权限。未授权工作区对网关 API 隐藏，任何直接访问均强制返回 `403 Forbidden`，运行中关闭开关将立即以 `4403` 状态码断开存量连接。
- **防碰撞排他租约与池化申领**：支持指定环境申领与空闲池自动分配（默认 `120s` 滑动 TTL 自动续期与超时回收），彻底消除多子智能体（Subagents）并发操作同一窗口的竞态冲突。
- **独立只读验收通道（`mode="readonly"`）**：网关在 HTTP 与 WebSocket 双层实施严格 C++ 原生只读方法白名单，放行布局、无障碍树、DOM 快照与截屏，硬性拦截 `Input.*`、`Runtime.*`、`Page.navigate`、`Network.getCookies` 等一切写操作与敏感数据读取。

### 4. 零注入原生 CDP 执行器与瞬态网络自愈
- **零高层封装、零脚本注入**：客户端 `fp_harness_core.py` 直接基于原生 CDP WebSocket 通信，不使用 Playwright/Puppeteer 高层封装，不调用 `Runtime.enable`、`Runtime.evaluate` 或 `Page.addScriptToEvaluateOnNewDocument`。
- **单 RTT 快照与离屏 Pillow 视觉标注（Out-of-Band SoM）**：单次并发采集 `Page.getLayoutMetrics`、`Accessibility.getFullAXTree`、`DOMSnapshot.captureSnapshot`（配合 `DOM.getNodeForLocation` 剔除被弹窗遮挡元素）及原始 PNG 截图，在客户端本地内存中通过 `Pillow` 绘制四角防碰撞 `[N]` 标签框，与文本引用 `@eN` 严格同号，网页端零任何 DOM 痕迹。
- **三层显式坐标体系与批量熔断**：支持语义引用 `ref="@eN"`、视觉标签 `mark=N`、以及强制声明坐标空间（`norm_1000` / `image_px` / `viewport_css`）的具名 `(x, y)` 坐标（自动完成 DPR 物理像素网格对齐）。支持多步动作批量下发（`Batch Actions`），遇到页面跳转、新标签页弹出或对话框时自动熔断并返回最新快照。
- **瞬态网络抖动自动退避重试**：内置针对代理瞬断、连接超时、HTTP `502/503/504` 及空白未就绪文档的指数退避重试机制（最多重试 3 次，间隔 `1.2s -> 2.5s -> 4.0s`），避免单次网络波动中断长程任务。

### 5. 合规边界与人工接力隐私保护（Human-in-the-Loop Handoff）
- **被动合规门禁检测**：自动识别登录过期、二次验证（2FA/OTP）及人机验证门禁并在 5 行紧凑状态头（HUD）中提示，严守合规原则，绝不尝试自动点击、破解或绕过人机验证挑战。
- **接管期断流防窥**：调用 `fp_request_handoff` 后，目标窗口自动切换红框并按队列顺序置顶聚焦，网关立即以 `4423` 关闭该环境存量自动化连接，并在挂起期间拦截一切读写与截屏请求（返回 `423 ENV_HANDOFF_PENDING`），确保人工输入密码与验证码期间零画面外泄；操作员在控制台点击“完成接管”后即可无缝恢复。

---

## 仓库目录结构

```text
.
├── .github/
│   └── workflows/
│       └── tests.yml                   # GitHub Actions 自动化编译与回归测试工作流
├── server/                             # 服务端容器构建与编排目录
│   ├── Dockerfile                      # fp-browser 多工作区桌面与指纹浏览器镜像定义
│   ├── entrypoint.sh                   # Xorg / xrdp (H.264) / VNC / Openbox 启动编排脚本
│   ├── fp_manager.py                   # 多工作区管理守护进程、Web 控制台与全协议代理中继
│   ├── fp_decor.py                     # X11 穿透式彩色边框与状态铭牌渲染守护进程
│   ├── compose.yaml                    # Docker Compose 双服务编排配置 (fp-browser + fp-gateway)
│   └── gateway/
│       ├── Dockerfile                  # fp-gateway 轻量网关镜像定义
│       └── app.py                      # 受控 CDP 网关、Capability Lease 锁与只读白名单实现
├── mcp/                                # 客户端跨平台 MCP Server 目录
│   ├── fp_browser_mcp.py               # 标准 JSON-RPC 2.0 stdio MCP 服务端 (支持双帧格式)
│   ├── fp_harness_core.py              # 原生 CDP 调度核心、离屏 Pillow SoM 与自动退避重试引擎
│   └── requirements.txt                # 客户端 Python 依赖清单
├── skills/
│   └── remote-shared-browser/
│       └── SKILL.md                    # 配套智能体操作规范与多工作区协同技能文档
├── tests/
│   └── test_security_and_concurrency.py # 鉴权矩阵、代理事务回滚与 11 项并发竞态自动化测试集
├── .env.example                        # 服务端与客户端完整环境变量示例模板
└── README.md                           # 项目说明文档
```

---

## 服务端 Docker Compose 快速部署

### 1. 前置要求
- Linux 宿主机（推荐 Debian 12+ / Ubuntu 22.04+，x86_64 架构）
- Docker Engine 24.0+ 与 Docker Compose v2

### 2. 配置环境变量
克隆仓库后，在 `server/` 目录下创建 `.env` 配置文件（可直接基于根目录 `.env.example` 复制修改）：

```bash
git clone https://github.com/ashvvvvv/agent-fingerprint-browser.git
cd agent-fingerprint-browser
cp .env.example server/.env
```

使用 OpenSSL 生成高强度随机 `CDP_TOKEN` 与 `MANAGER_INTERNAL_TOKEN`，并编辑 `server/.env` 填入实际凭据：

```bash
openssl rand -hex 24   # 用于 CDP_TOKEN
openssl rand -hex 32   # 用于 MANAGER_INTERNAL_TOKEN
```

关键环境变量说明：

| 变量名 | 必填 | 默认值 / 示例 | 说明 |
| :--- | :---: | :--- | :--- |
| `CDP_TOKEN` | 是 | 随机 48 位十六进制字符串 | 受控 CDP 网关路径鉴权密钥（未设置或为空时 `fp-gateway` 强制拒绝启动） |
| `ADMIN_PASSWORD` | 是 | 高强度管理员密码 | Web 管理控制台（`:9300`）登录密码（PBKDF2 校验，未配置时拒绝密码登录） |
| `MANAGER_INTERNAL_TOKEN` | 是 | 随机 64 位十六进制字符串 | `fp-browser`、`fp-gateway` 与桌面辅助进程之间的内部鉴权密钥（`X-Internal-Token`），与 `CDP_TOKEN` 严格分离 |
| `ENABLE_NOVNC` | 否 | `true` | 是否启动 `TigerVNC + noVNC` Web 桌面通道；设为 `false` 时仅启用 `xrdp` 与管理器 |
| `VNC_PASSWORD` | 条件必填 | 高强度自定义密码 | `ENABLE_NOVNC=true` 时必填，强制启用 `VncAuth`（缺失时容器立即报错退出）；`ENABLE_NOVNC=false` 时可留空免填 |
| `RDP_USER` | 否 | `admin` | RDP 远程桌面登录用户名 |
| `RDP_PASSWORD` | 是 | 高强度自定义密码 | RDP 远程桌面登录密码 |
| `PUBLIC_GATEWAY_URL` | 否 | `https://cdp.example.com` | 网关公网 HTTPS 地址（用于控制台展示连接信息） |
| `PUBLIC_WS_BASE` | 否 | `wss://cdp.example.com` | 网关公网 WSS 地址（用于重写 `/json/version` 调试地址） |
| `FP_SEED` | 否 | `10042001` | 默认工作区 `env-01` 初始指纹随机种子 |
| `FP_PLATFORM` | 否 | `windows` | 默认工作区平台标识（`windows` / `macos` / `linux`） |
| `FP_LANG` | 否 | `en-US` | 默认工作区浏览器语言 |
| `FP_TIMEZONE` | 否 | `UTC` | 默认工作区时区（如 `Asia/Shanghai`、`America/New_York`） |
| `SCREEN_SIZE` | 否 | `1920,1080` | 虚拟桌面分辨率（宽,高） |

### 3. 构建并启动容器组

```bash
cd server
docker compose up -d --build
```

> [!IMPORTANT]
> `fp-gateway` 通过 `network_mode: service:fp-browser` 与主容器共享网络命名空间以实现零延迟本地回环转发。后续若单独更新或重建 `fp-browser`，请务必执行 `docker compose up -d --build --force-recreate` 同步重建两个容器。

### 4. 服务端口与反向代理建议

| 宿主机默认映射端口 | 容器内部端口 | 服务说明 | 公网暴露建议 |
| :--- | :---: | :--- | :--- |
| `0.0.0.0:53389` | `3389/tcp` | `xrdp` H.264 低延迟远程桌面直连 | 可按需开放并配合防火墙源 IP 限制与强口令 |
| `127.0.0.1:6081` | `6080/tcp` | Web `noVNC` 远程桌面通道 | 建议仅绑定本机，通过 Caddy `forward_auth` 复用控制台统一一次登录 |
| `127.0.0.1:9300` | `9300/tcp` | `fp_manager` 多工作区 Web 管理控制台 | 建议仅绑定本机，通过 Caddy 挂载 HTTPS（`/panel/*`）作为全站统一登录入口 |
| `127.0.0.1:9224` | `9224/tcp` | `fp-gateway` 受控 CDP 网关入口 | 建议通过 Caddy/Nginx 反向代理为独立 HTTPS/WSS 域名 |

生产环境 Caddyfile 反向代理参考示例（**全站统一一次登录**：使用 `forward_auth` 替代重复的 `basic_auth`，未登录访问 `/` 自动跳转 `/panel/?next=/`，未登录 `/websockify` 返回 `401` 硬拦截；登录一次后 24 小时内访问 `/` 远程桌面与 `/panel/` 控制台均无需二次输密，同时底层 `5900`/`6080` 依然强制 `VncAuth` 保护）：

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

---

## 多协议代理支持

在多工作区管理控制台（本地 `:9300` 或桌面快捷键 `Ctrl+Alt+M`）创建或编辑任意工作区时，可直接填入单条代理节点 URI。`fp_manager.py` 内置静态编译 `sing-box` 核心，自动为每个配置了代理的工作区分配独立的本地 HTTP 监听端口（`127.0.0.1:<relay_port>`），并配合浏览器 `--host-resolver-rules="MAP * ~NOTFOUND , EXCLUDE 127.0.0.1"` 强制所有域名经由远端代理出口解析，防止本地 DNS 泄露。

### 支持的代理协议矩阵与格式示例

| 协议类别 | URI 协议头 | 支持特性 | 标准配置格式示例（占位符） |
| :--- | :--- | :--- | :--- |
| **Shadowsocks** | `ss://` | 经典 AEAD（`aes-128/192/256-gcm`、`chacha20-ietf-poly1305`、`xchacha20-ietf-poly1305` 等），兼容 SIP002、Legacy Base64 与明文格式 | `ss://aes-256-gcm:<PASSWORD>@proxy.example.com:8388#work-node` |
| **Shadowsocks 2022** | `ss://` | `2022-blake3-aes-128-gcm`、`2022-blake3-aes-256-gcm`、`2022-blake3-chacha20-poly1305` | `ss://2022-blake3-aes-256-gcm:<BASE64_KEY>@proxy.example.com:8389#ss2022-node` |
| **VLESS** | `vless://` | 支持 Reality（`pbk` / `sid` / `fp`）、TLS、XTLS Vision（`flow=xtls-rprx-vision`）、WebSocket、gRPC、TCP | `vless://<UUID>@proxy.example.com:443?security=reality&sni=www.example.com&fp=chrome&pbk=<PUBLIC_KEY>&sid=<SHORT_ID>&type=tcp&flow=xtls-rprx-vision#vless-reality` |
| **VMess** | `vmess://` | 兼容标准 `vmess://<base64-json>` 分享链接与 URL 参数格式，支持 TLS / WS / gRPC / TCP | `vmess://<BASE64_ENCODED_VMESS_JSON>` |
| **Trojan** | `trojan://` | 支持标准 TLS、SNI 指定、WebSocket 与 gRPC 传输层 | `trojan://<PASSWORD>@proxy.example.com:443?security=tls&sni=proxy.example.com&type=ws&path=/ws#trojan-ws` |
| **Hysteria 2** | `hy2://` / `hysteria2://` | 基于 QUIC，支持 `sni`、`obfs=salamander`（`obfs-password`）及上下行带宽配置 | `hy2://<PASSWORD>@proxy.example.com:8443?sni=proxy.example.com&obfs=salamander&obfs-password=<OBFS_PW>#hy2-node` |
| **TUIC v5** | `tuic://` | 支持 `uuid:password` 认证、`congestion_control`（如 `bbr`）、`alpn` 与 `udp_relay_mode` | `tuic://<UUID>:<PASSWORD>@proxy.example.com:8444?congestion_control=bbr&alpn=h3&sni=proxy.example.com#tuic-node` |
| **SOCKS** | `socks5://` / `socks5h://` / `socks4://` | 支持无认证与用户名密码认证上游桥接 | `socks5://<USERNAME>:<PASSWORD>@198.51.100.10:1080` |
| **HTTP / HTTPS** | `http://` / `https://` | 支持 Basic Auth 账密认证与 TLS 加密上游代理自动中继 | `http://<USERNAME>:<PASSWORD>@198.51.100.10:8080` |

### 代理模式切换规则与无损回滚机制
系统严格区分工作区的持久化目标代理（`desired_proxy`）与当前运行中浏览器实际挂载的代理状态（`applied_proxy`），遵循以下切换与回滚准则：

1. **全字段预校验原子事务**：提交工作区配置变更时，服务端先对全部字段、代理 URI 语法及 `sing-box check` 配置合法性进行统一预检；任一参数非法即整体原子拒绝，绝不产生部分字段被修改的脏状态。
2. **直连 -> 代理（浏览器运行中）**：因直连启动的 Chromium 未挂载 `--proxy-server` 参数，保存代理配置后保持当前窗口不断流，标记 `needs_restart=true`（`proxy_apply_status="pending_restart"`，待重启浏览器生效，绝不虚假报告代理已生效）。
3. **代理 -> 直连（浏览器运行中）**：清空代理配置后**继续保留当前本地 `sing-box` 中继进程运行**，防止已携带 `--proxy-server` 参数的运行中浏览器断网，同时标记 `needs_restart=true`（`pending_restart`），待重启工作区后正式切换为本机直连。
4. **代理 A -> 代理 B（运行期热切换与失败自动回滚）**：先在本地临时随机端口试启动代理 B 验证可正常监听，随后在工作区固定中继端口执行平滑热切换；若固定端口切换失败，立即自动回滚拉起原代理 A 中继进程，保持运行态与持久化配置一致，绝不静默断网或跌落为直连。
5. **`apply_immediately=True` 立即应用补偿回滚与活跃租约防误杀**：当对运行中工作区携带 `apply_immediately=true` 触发立即重启时，服务端在 `profile_lock` 与 `state_lock` 临界区内实时复核当前是否存在活跃租约、隐式连接或人工接管（存在且非 `force` 时立即拒绝并返回 `409 ENV_ACTIVE_LEASE`），重启过程中若固定端口代理或 Chromium 启动失败则自动将全部配置字段完整回滚至旧快照并重新拉起原工作区运行态；若工作区当前处于已停止状态，则仅原子校验并保存新配置（下次启动天然生效，`needs_restart=false`），不会意外拉起已关闭的浏览器。
6. **中继异常感知与最小权限保护**：后台实时监控 `sing-box` 进程退出状态，意外退出时立即标记 `relay_error`（代理进程异常）；运行时配置文件 `/tmp/fp-sb-<env_id>.json` 强制 `0600` 权限并在停止时清理，所有 API 与前端仅回显 `<scheme>://***@<host>:<port>` 脱敏摘要。

---

## 受控网关 API 与能力租约锁说明

`fp-gateway` 位于客户端智能体与内部浏览器实例之间，所有受保护接口均以 `/<CDP_TOKEN>` 作为路径前缀鉴权。

### 1. 核心 HTTP 与 WebSocket 端点

| 方法与路径 | 用途说明 |
| :--- | :--- |
| `GET /healthz` | 网关存活健康检查（不暴露敏感信息） |
| `GET /<CDP_TOKEN>/profiles` | 列出所有已启用 `agent_enabled` 的工作区状态、`availability`、活动标签页及脱敏租约摘要 |
| `GET /<CDP_TOKEN>/profiles/<env_id>` | 获取单个授权工作区的详细运行态势、视口尺寸、窗口坐标与人工接管状态 |
| `POST /<CDP_TOKEN>/profiles/claim` | 从空闲池自动选取一个 `availability="free"` 的授权工作区原子加锁并后台启动 |
| `POST /<CDP_TOKEN>/profiles/<env_id>/claim` | 对指定工作区申领 `exclusive`（默认读写）或 `readonly`（只读验收）能力租约 |
| `POST /<CDP_TOKEN>/profiles/<env_id>/renew` | 凭 `X-Lease-Id` 请求头续期租约 TTL（默认 `120s`，上限 `1800s`） |
| `POST /<CDP_TOKEN>/profiles/<env_id>/release` | 主动释放持有的工作区租约 |
| `POST /<CDP_TOKEN>/profiles/<env_id>/handoff` | 请求人工接力挂起：暂停自动化租约、置顶目标窗口并切换红框、断开存量自动化 WS |
| `GET /<CDP_TOKEN>/profiles/<env_id>/wait-resume` | 长轮询等待人工处理完毕（传入 `seq` 与 `timeout`，期间不消耗大模型 Token） |
| `POST /<CDP_TOKEN>/profiles/<env_id>/resume` | 解除挂起状态并恢复智能体访问权限 |
| `WSS /<CDP_TOKEN>/l/<lease_id>/p/<env_id>/devtools/browser/...` | 绑定租约凭证的受控 CDP 多路复用 WebSocket 通道 |

### 2. 租约模式与网关状态码语义

- **`exclusive`（排他读写模式）**：同一时刻仅允许一个持有者在目标工作区执行交互操作。工作区已锁定时，其他无锁或异锁客户端发起连接将收到 `409 Conflict` 或 `423 Locked`。
- **`readonly`（只读巡检沙箱模式）**：供独立验收智能体（Verifier）在不干扰主流程焦点与状态的前提下采集截图与可交互树。任何非白名单 CDP 方法调用均被网关直接拦截并返回 JSON-RPC 错误 `-32001`。
- **实时断流状态码**：
  - `403` / WebSocket `4403`：工作区未开启 `agent_enabled` 或运行中被管理员撤回授权。
  - `409` / WebSocket `4409`：租约已过期或被冲突锁抢占。
  - `423` / WebSocket `4423`：工作区处于 `ENV_HANDOFF_PENDING` 人工接管保护期、租约过期（`LEASE_EXPIRED`）或存在并发隐式写连接占用（`ENV_BUSY_IMPLICIT`）。

### 3. 并发安全与幂等保障

- **排他抢占与池化只读上限**：多协程并发抢占同一工作区 `exclusive` 租约严格保证单赢家获锁（其余返回 `409`）；定向与池化申领共用统一校验逻辑，每工作区并发 `readonly` 租约上限为 `5`，满额后池化分配自动跳过该工作区。
- **隐式 CDP 写连接与无租约 HTTP 写端点全覆盖互斥**：兼容无 `lease_id` 的单客户端直连模式，网关在建立上游 WebSocket 以及转发任何无租约 CDP HTTP 写请求（如 `json/new`、`json/close/*`、`json/activate/*` 及非 `GET` 请求）前，均通过 `ws-acquire` 原子占用每环境唯一的隐式互斥槽位（三阶段状态机 `acquiring -> handshaking -> active`，保障冷启动超过 5s 期间预约槽位不被后台状态同步误回收），并发第二个隐式写请求立即返回 `423 ENV_BUSY_IMPLICIT`，连接或请求结束自动释放。
- **异步冷启动二次重验（防 TOCTOU）**：工作区维护单调递增状态纪元（`state_epochs`）。当 `claim` 或 CDP 接入触发异步冷启动浏览器时，启动完成后强制二次校验 `agent_enabled` 与 `handoff` 状态；若冷启动窗口期内发生撤权或人工接管，立即回滚清理预约并返回 `403` / `423`。
- **申领幂等去重（`Idempotency-Key`）**：`claim` 接口支持 `Idempotency-Key` 请求头与 `request_id` 字段（服务端维护 `120s` 幂等窗口）。客户端在重试循环外生成固定幂等键，网络抖动导致首次响应丢失时重试可直接取回原 `lease_id`，杜绝误报 `409` 与幽灵租约。
- **客户端同进程并发隔离**：`fp_harness_core.py` 按 `env_id` 维护独立异步操作锁，确保同一工作区的批量动作（`fp_act`）与快照刷新（`RefTable`）严格串行不串号，不同工作区之间完全并行无阻塞；同进程并发调用 `fp_verify_readonly` 采用独立局部租约与局部 CDP 会话，互不覆盖主独占会话的 `RefTable` 或误释放兄弟巡检租约。

---

## 客户端 MCP 工具集与多平台挂载指南

`mcp/fp_browser_mcp.py` 采用纯标准库 + 轻量异步依赖实现标准 JSON-RPC 2.0 stdio MCP 协议（自适应识别换行分隔 JSON 与 `Content-Length` 帧头，兼容协议版本 `2024-11-05` 至 `2026-07-28`），在 Linux、macOS 与 Windows 下均可直接运行。

### 1. 安装客户端 Python 依赖

建议使用 Python 3.10 及以上版本创建独立虚拟环境：

```bash
# Linux / macOS
python3 -m venv ~/.fp-browser-venv
~/.fp-browser-venv/bin/pip install -r mcp/requirements.txt

# Windows (PowerShell)
python -m venv $HOME\.fp-browser-venv
& "$HOME\.fp-browser-venv\Scripts\pip.exe" install -r mcp\requirements.txt
```

### 2. 网关地址读取优先级
`fp_harness_core.py` 按以下优先级自动定位受控网关地址（客户端对模型上下文自动隐藏 Token 与原始 `lease_id`）：
1. 环境变量 `FP_BROWSER_CDP_URL`（推荐，格式：`https://cdp.example.com/<CDP_TOKEN>`）
2. 环境变量 `BROWSER_CDP_URL`
3. 配置文件 `~/.hermes/config.yaml`（或 `$HERMES_HOME/config.yaml`）中的 `browser.cdp_url` 字段

### 3. 内置 MCP 工具一览

| 工具名称 | 类型 | 功能说明 |
| :--- | :---: | :--- |
| `fp_list_envs` | 只读 | 列出全部已授权工作区、边框颜色、运行状态、空闲状态（`availability`）与挂起队列信息 |
| `fp_claim_env` | 租约 | 申领指定 `env_id`（或 `"auto"` 自动分配）排他租约，必要时在后台静默启动浏览器 |
| `fp_observe` | 只读 | 单 RTT 采集 5 行紧凑 HUD 状态头、`@eN` 可交互元素表及可选离屏标注截图（`compact` / `som` / `raw`） |
| `fp_act` | 交互 | 执行单步或批量原生交互动作（支持 `@eN`、`mark=N`、显式 `coord_space` 坐标，内置微等待与跳转熔断） |
| `fp_verify_readonly` | 只读 | 自动申请短期 `readonly` 租约完成硬件级只读快照验收，采集完毕立即自动释放租约 |
| `fp_request_handoff` | 协同 | 遇到登录失效、2FA 或人机验证门禁时暂停自动化，置顶红框请求人工处理，可选长轮询等待恢复 |
| `fp_release_env` | 租约 | 任务结束释放工作区租约并关闭本地持久化 CDP 会话 |

---

### 4. 主流 AI 客户端标准挂载示例

以下配置请将 `/path/to/agent-fingerprint-browser`、虚拟环境 Python 路径以及 `https://cdp.example.com/your-cdp-token` 替换为实际值。同时建议将 `skills/remote-shared-browser/SKILL.md` 复制到对应客户端的技能目录，使模型充分掌握三层定位与人工接力规范。

#### (1) Hermes 挂载配置

1. 复制技能文件至 `~/.hermes/skills/remote-shared-browser/SKILL.md`：
   ```bash
   mkdir -p ~/.hermes/skills/remote-shared-browser
   cp skills/remote-shared-browser/SKILL.md ~/.hermes/skills/remote-shared-browser/SKILL.md
   ```
2. 在 `~/.hermes/config.yaml` 中配置 `browser.cdp_url` 并注册 `fp_browser` MCP 服务（`fp_harness_core.py` 会自动复用 `browser.cdp_url`，无需重复暴露密钥）：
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

#### (2) Claude Code 挂载配置

可通过命令行一键注册，或写入项目根目录 `.mcp.json` / 用户级 `~/.claude.json`：

```bash
claude mcp add --transport stdio fp-browser \
  --env FP_BROWSER_CDP_URL="https://cdp.example.com/your-cdp-token" \
  -- ~/.fp-browser-venv/bin/python /path/to/agent-fingerprint-browser/mcp/fp_browser_mcp.py
```

JSON 配置文件格式（`.mcp.json`）：

```json
{
  "mcpServers": {
    "fp-browser": {
      "command": "/Users/your-user/.fp-browser-venv/bin/python",
      "args": [
        "/path/to/agent-fingerprint-browser/mcp/fp_browser_mcp.py"
      ],
      "env": {
        "FP_BROWSER_CDP_URL": "https://cdp.example.com/your-cdp-token",
        "FP_AGENT_OWNER": "claude-code"
      }
    }
  }
}
```

可选：将 `skills/remote-shared-browser/SKILL.md` 放入 `~/.claude/skills/remote-shared-browser/SKILL.md`。

#### (3) Codex 挂载配置

编辑 `~/.codex/config.toml` 添加 `mcp_servers.fp_browser` 配置段，并可将 `skills/remote-shared-browser/SKILL.md` 复制至 `~/.codex/skills/remote-shared-browser/SKILL.md`：

```toml
[mcp_servers.fp_browser]
command = "/Users/your-user/.fp-browser-venv/bin/python"
args = ["/path/to/agent-fingerprint-browser/mcp/fp_browser_mcp.py"]

[mcp_servers.fp_browser.env]
FP_BROWSER_CDP_URL = "https://cdp.example.com/your-cdp-token"
FP_AGENT_OWNER = "codex-cli"
```

#### (4) Cursor 挂载配置

编辑全局 `~/.cursor/mcp.json` 或工作区 `.cursor/mcp.json`：

- **Linux / macOS 示例**：
  ```json
  {
    "mcpServers": {
      "fp-browser": {
        "command": "/Users/your-user/.fp-browser-venv/bin/python",
        "args": [
          "/path/to/agent-fingerprint-browser/mcp/fp_browser_mcp.py"
        ],
        "env": {
          "FP_BROWSER_CDP_URL": "https://cdp.example.com/your-cdp-token",
          "FP_AGENT_OWNER": "cursor-agent"
        }
      }
    }
  }
  ```

- **Windows 示例**：
  ```json
  {
    "mcpServers": {
      "fp-browser": {
        "command": "C:\\Users\\your-user\\.fp-browser-venv\\Scripts\\python.exe",
        "args": [
          "D:\\repos\\agent-fingerprint-browser\\mcp\\fp_browser_mcp.py"
        ],
        "env": {
          "FP_BROWSER_CDP_URL": "https://cdp.example.com/your-cdp-token",
          "FP_AGENT_OWNER": "cursor-agent"
        }
      }
    }
  }
  ```

---

## 自动化回归测试

仓库内置基于真实 `asyncio` 同步原语（`Barrier` / `Event`）的端到端回归测试集，覆盖管理端登录与 CSRF 鉴权、内部服务令牌隔离、一次性桌面票据、代理状态机切换与故障自动回滚、以及全部 11 类多智能体并发竞态场景：

```bash
pytest tests/test_security_and_concurrency.py -v
```

---

## 安全与合规准则

1. **凭据零入库**：切勿将 `.env`、真实 `CDP_TOKEN`、远程桌面密码、代理节点明文链接或持久化的浏览器 Profile 目录提交至代码仓库（根目录 `.gitignore` 已默认排除）。
2. **上下文自动脱敏**：`fp_harness_core.py` 内置全量输出脱敏过滤器，自动剥离返回给大语言模型的含密钥 URL 与原始 `lease_id`，防止在多轮对话日志中泄露网关凭据。
3. **人机协同合规边界**：本工具定位于企业多工作区日常巡检与辅助运维。当页面出现人机验证挑战（CAPTCHA / Turnstile 等）、双因素认证（2FA/OTP）、登录态失效或涉及资金/权限变更等高风险确认步骤时，智能体必须立即调用 `fp_request_handoff` 交由人类操作员在远程桌面完成，严禁使用任何自动化手段尝试绕过验证机制。
