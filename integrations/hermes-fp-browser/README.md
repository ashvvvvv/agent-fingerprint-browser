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

### 2. 配置网关连接地址（任选一种，防升级覆盖）

> **注意**：请不要将其配置到 Hermes 的 `BROWSER_CDP_URL`（否则 Hermes 会走单连接静态覆盖，跳过多环境租约池与 `localhost` 混合路由）。重要账号保护建议直接在指纹浏览器 Web 控制台将对应环境切换为 **「仅点名」**，无需在客户端重复写规则。

**方式 A（推荐，不怕 `.env` 升级重置）：直接写在 `~/.hermes/config.yaml` 或插件目录 `~/.hermes/plugins/fp-browser/config.json`**

```yaml
# ~/.hermes/config.yaml
plugins:
  enabled:
    - fp-browser
  entries:
    fp-browser:
      settings:
        cdp_url: "https://cdp.your-domain.com/<YOUR_CDP_TOKEN>"

browser:
  cloud_provider: fp-browser
```

**方式 B：写在 `~/.hermes/.env`**

```env
FP_BROWSER_CDP_URL=https://cdp.your-domain.com/<YOUR_CDP_TOKEN>
```

启用后，Hermes 原生 `browser_exec` 与 `browser_vault` 即自动运行在你的指纹浏览器工作区池上；需要固定某个账号环境或人工过盾时，Agent 可直接调用 `fp_workspaces` 与 `fp_handoff`。
