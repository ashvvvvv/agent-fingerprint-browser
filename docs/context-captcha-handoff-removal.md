# 上下文：删除人机验证强制劫持 + 接入 drag 拖拽动作

来源：TRAE 分享会话 <https://share.traecontent.cn/share/VCD4AC7V9I0WFM?enter_from=pc>（2026-12-07）

## 需求

对 `agent-fingerprint-browser` 做二次开发：删除「遇到人机验证就强制劫持、不允许 AI 操作」的逻辑，让 AI 能自己点验证码复选框、拖滑块。仅保留 2FA、登录过期、高风险确认场景的人工接管。

## 项目结构

- `server/`：Docker 化部署的多环境指纹浏览器管理端。`fp_manager.py` 管环境 / 代理 / 租约，`gateway/` 做 CDP 鉴权与只读过滤，另含 noVNC / RDP 远程桌面与 X11 红框提醒。
- `mcp/`：给 AI 用的 stdio MCP Server，直连原生 CDP，提供 `fp_list_envs` / `fp_claim_env` / `fp_observe` / `fp_act` / `fp_verify_readonly` / `fp_request_handoff` / `fp_release_env`。
- `skills/`：配套的 AI 操作规范。

## 已完成改动（工作区未提交）

| 文件 | 改动 |
| --- | --- |
| `mcp/fp_harness_pkg/observation.py` | 删除 Cloudflare / reCAPTCHA / hCaptcha / 滑块等 CAPTCHA 检测分支，验证码页面不再返回 `handoff_required`；仅保留 `2fa_required`、`login_expired` |
| `mcp/fp_harness_pkg/harness.py` | 删除 CAPTCHA 场景下 click / type / press 的批量拦截，以及 `_resolve_action_target` 对 "verify you are human" / "i'm not a robot" 元素的硬性拒绝；新增 `drag` 分支 |
| `mcp/fp_harness_pkg/input_dispatch.py` | 新增 `dispatch_mouse_drag()`：`mousePressed → 插值 mouseMoved → mouseReleased`，复用现有 `quantize_coord`，异常 / 取消时兜底释放左键 |
| `mcp/fp_browser_mcp.py` | 移除「禁止 AI 碰人机验证、必须转人工」的工具描述；`fp_act` 动作枚举新增 `drag`，暴露 `from` / `to` / `duration_ms` |
| `skills/remote-shared-browser/SKILL.md`、`README.md` | 改为 AI 可直接点击 / 拖动完成 CAPTCHA，`fp_request_handoff` 只用于 2FA、登录过期和高风险确认 |

## 关键结论

1. **浏览器 / 网关侧不需要改。** `server/gateway/gateway_pkg/cdp_proxy.py` 的只读过滤只在 `effective_mode == "readonly"` 时生效，非只读时直接 `await ws_up.send_str(msg.data)` 透传；`fp_act` 走 exclusive 租约（`agent_lease.py`），因此 `Input.dispatchMouseEvent` 会原样到达 Chromium。唯一会拦的是 `fp_verify_readonly` 那种只读检查模式，它本就是为禁止写操作设计的，不属于 AI 正常操作链路。
2. **保留项是有意的。** `captcha_challenge` 仍留在 `VALID_HANDOFF_REASONS` / `fp_request_handoff` 的 reason 枚举里，供 AI 主动请求人工协助，但不再自动触发；鼠标释放兜底、坐标量化属于必要逻辑。
3. **反面教训（跑偏的「drag 提取参考包」）。** 工作区根目录的 `drag_dispatch.py`、`drag_target.py`、`harness_drag_handler.py`、`drag_schema.json` 是其他 AI 产出的参考片段，问题在于：
   - `harness_drag_handler.py` 把 `drag` 加回「验证码出现时要拦截的动作」列表，等于把刚删掉的功能又加回来；
   - `drag_target.py` / `drag_schema.json` 引入字段白名单、`additionalProperties: false`、端点二选一、`duration_ms` 限死 100–5000ms 等比主线更严的重复校验，会误杀 AI 的正常调用；
   - 它的 README 自相矛盾（声称去掉验证码策略，又要求接入时把 drag 加进合规门禁）。

   这些文件已被仓库原生实现取代，可以删除，避免误导。

## drag 调用示例

```json
{
  "type": "drag",
  "from": {"x": 420, "y": 380, "coord_space": "viewport_css"},
  "to": {"x": 600, "y": 382, "coord_space": "viewport_css"},
  "duration_ms": 900
}
```

端点支持 `{"ref": "@e3"}` / `{"mark": 3}`，或 `{"x": …, "y": …, "coord_space": "viewport_css"}`；`duration_ms` 默认 600。

## 遗留待办

- Hermes 原生链路（`integrations/hermes-fp-browser/SKILL.md`、`tools.py`）仍写着 "Never attempt to solve CAPTCHAs / call fp_handoff"，属于 agent 提示词层的拦截，尚未清理。
- 上述改动仍在工作区未提交。
- 验证码处理技能需基于真实站点实测持续优化，详见 `skills/captcha-solving/SKILL.md`。

## 验证记录

- 假 CDP 会话测试：事件序列为 press → 6 个 move → release，末点坐标正确。
- 仓库回归测试：`44 passed`。
- 本地判定：CAPTCHA 文本 → `clear`；2FA → `handoff_required/2fa_required`；登录过期 → `handoff_required/login_expired`。
