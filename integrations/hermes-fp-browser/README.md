# Hermes Agent Native Browser Provider (`fp-browser`)

将 `agent-fingerprint-browser` 直接挂载为 **Hermes Agent** 的原生浏览器后端（`BrowserProvider`），保留 Hermes 原生 `browser_exec`（Python 批量脚本、持久化工作目录、原生视觉截图）、`browser_vault`（1Password / Bitwarden / 2FA 零知识自动填充）与本地 `localhost` 混合路由，同时获得：

- **Apostate 155 多环境指纹隔离** 与每环境独立 `sing-box` / `Xray` 代理；
- **动态独占租约与后台续租**（并发子智能体或命名 `session` 自动分配不同空闲环境，任务结束自动归还）；
- **网关无损防污染保护（Stealth Guard）**：服务端自动拦截 `hermes-dialog-bridge` 对页面主世界 `window.alert/confirm/prompt` 的覆写，自动回退至纯净原生 `Page.javascriptDialogOpening`，不伤指纹且不影响 Playwright / MCP 等任何其他客户端；
- **专属伴生工具**：`fp_workspaces`（查看工作区、按 `env_id` 或 `tags` 固定绑定店铺/社媒账号环境）与 `fp_handoff`（遇到验证码/二步验证一键挂起 `423` 并转交 Web noVNC / RDP 桌面人工处理）。

## 快速接入（3 步）

### 1. 安装插件目录到 Hermes

```bash
mkdir -p ~/.hermes/plugins
cp -r integrations/hermes-fp-browser ~/.hermes/plugins/fp-browser
```

### 2. 配置网关连接地址（`~/.hermes/.env`）

> **注意**：请使用 `FP_BROWSER_CDP_URL`（**不要**设置 `BROWSER_CDP_URL`，否则 Hermes 会将其视为静态单连接覆盖，从而跳过多环境租约池与 `localhost` 混合路由）。

```env
FP_BROWSER_CDP_URL=https://cdp.your-domain.com/<YOUR_CDP_TOKEN>
# 可选：默认按标签筛选工作区（逗号分隔）
# FP_BROWSER_TAGS=us-shop,tier1
# 可选：自签名内网 HTTPS 证书可设为 false
# FP_BROWSER_VERIFY_SSL=true
```

### 3. 启用插件并切换浏览器后端（`~/.hermes/config.yaml`）

```yaml
plugins:
  enabled:
    - fp-browser

browser:
  cloud_provider: fp-browser
```

启用后，Hermes 原生 `browser_exec` 与 `browser_vault` 即自动运行在你的指纹浏览器工作区池上；需要固定某个账号环境或人工过盾时，Agent 可直接调用 `fp_workspaces` 与 `fp_handoff`。
