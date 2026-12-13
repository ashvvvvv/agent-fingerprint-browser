# 表单流程延迟基准

相同提交、同一 Chromium 和一次性测试工作区上，分别跑两条路径；不要同时抢同一个工作区。两次都排除前两轮预热，建议保留 30 轮样本。测试页完全离线，每次输入唯一测试字符串，点击后校验计数与该字符串，不会重按。

远端 MCP 客户端，按已经配置的授权网关环境变量运行：

```bash
python scripts/bench_mcp_clicks.py --env-id env-test --scenario form --samples 30 --mode none
```

在浏览器宿主机运行：仅使用现有回环地址。通过进程环境提供网关的 `CDP_TOKEN`，不要放进命令行：

```bash
python scripts/mcp_local.py --benchmark-env env-test --scenario form --samples 30 --mode none
```

将 `--scenario form` 改为 `--scenario keyboard-form`，可测同一测试页的无鼠标路径：
观察 → 填写 → Tab → 核对按钮焦点并按 Enter → 核对保存结果。输出单独列出
`tab_action_ms`、`keyboard_activate_ms` 和 `saves_verified`；浏览器中的计数器
必须确认没有指针按下才算通过。不同路径执行的命令不完全相同，应分别作为后续回归基线。
`--scenario direct-keyboard-form` 用同一测试页、按引用聚焦保存按钮，跳过 Tab。
聚焦后仍核对页面、按钮身份和实时焦点，结果确认标准与键盘路径一致。

- `fixture_open_ms`：首次打开测试页，包含启动 CDP 和首个动作的成本，不混入热路径。
- `median_ms.initial_observe_ms`：每轮先找可用元素引用。
- `median_ms.wall_ms`、`wall_p95_ms`：观察 → 输入 → 点击 → 核对的总耗时。
- `median_ms` 也分别记录会话、操作和回执，可排查慢在网络还是页面等待。受 [Playwright Trace Viewer](https://playwright.dev/docs/trace-viewer) 将动作与耗时关联的做法启发。
- `--mode none` 仍会检查结果；它只不额外抓取回执。不要拿不同 mode 或样本数的结果直接比较。
- 不含大模型思考、人工输入或远程桌面帧率。无论远端跑得多快，都不能用它冒充同机或 Dot 原生实测。

开启计时的回执还会给出每步的 `action_ms`（该动作及其等待，不含步骤间的标签页检查）
和 `checkpoint_ms`（如有，单独记录结果核验）。表单基准分别输出文字输入、点击与核验的中位数，
无需把一个批次拆成多次工具调用，也不增加浏览器命令。各列中位数独立计算，不宜相加当作总中位数。

使用 `focus_mode:"element"` 的文本输入在浏览器成功滚动定位后不再查询鼠标四边形。
仍核对同一个文档、目标原生文本框的实时焦点和状态后才发文本；滚动失败保留旧检查，
指针模式不改。
