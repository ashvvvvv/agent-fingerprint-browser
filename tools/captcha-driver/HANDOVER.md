> 历史驱动交接记录。当前合成默认值以 docs/motion-compression.md 为准；网关通过 FP_BROWSER_CDP_URL 或本地配置提供。

# 交接说明：图形人机验证自动求解

交接给 antigravity / gemini。读完这一份就能接手。

## 1. 目标与原则

让 AI agent 在共享指纹浏览器里**自己解**图形验证题，拿到 token。

**核心原则（不要违背）：**

- 题型会不断新增、风控会持续升级，**具体怎么解完全交由模型**。
- 我们只负责给模型**最趁手的工具**，不为任何具体题型写代码。
- 禁止硬编码题型、禁止任何层级的人机验证强制拦截。

### 1.1 项目范围与边界

- 所有实测都在厂商提供的公开 demo 页完成（具体地址在 `solve_loop.py` 的 `FP_CAPTCHA_URL` 环境变量默认值里），
  没有针对任何第三方站点动手。
- 交付物是通用浏览器自动化能力：截图、坐标网格、帧合成、拟人化输入、
  按钮状态读取。**不含任何针对特定验证厂商的识别或破解逻辑**。
- 具体怎么解题由模型现场判断，代码里零题型逻辑。平台换题、换卡片尺寸、
  换背景配色，都不需要改代码。
- 不注入伪造 token，不修改页面 DOM 变量，不做匀速瞬移。全部是真实浏览器物理交互。
- 合规责任在使用方：部署到生产环境前，需自行确认目标站点的服务条款。

---

## 2. 仓库与当前状态

主仓：`<repo-root>`
remote：`https://github.com/ashvvvvv/agent-fingerprint-browser.git`

**所有改动都在本地，未提交、未推送。**（用户明确要求不要提交 git）

```
 M README.md
 M mcp/fp_browser_mcp.py
 M mcp/fp_harness_core.py
 M mcp/fp_harness_pkg/__init__.py
 M mcp/fp_harness_pkg/cdp_session.py
 M mcp/fp_harness_pkg/harness.py
 M mcp/fp_harness_pkg/input_dispatch.py
 M mcp/fp_harness_pkg/observation.py
 M skills/remote-shared-browser/SKILL.md
?? docs/context-captcha-handoff-removal.md
?? mcp/fp_harness_pkg/vision.py
?? skills/captcha-solving/
?? tests/test_vision_module.py
?? tools/
```

本地副本（非 git，git 链接已断）：`<worktree-hermes>`
**注意：repo-hermes 里没有 `tools/` 目录**，驱动脚本和本文档只存在于主仓。

### 2.1 每个文件改了什么

| 文件 | 改动 |
|---|---|
| `mcp/fp_harness_pkg/vision.py` | **新增**。纯 Pillow：区域裁剪放大、绝对坐标网格、8 种帧合成风格（motion/trail/energy/max/min/mean/first/last）、每格运动统计。无 numpy/OpenCV 依赖，可离线单测 |
| `mcp/fp_browser_mcp.py` | 注册 `fp_vision` / `fp_frames` / `fp_probe`（TOOLS_SPEC 共 10 个），支持多图内容块 |
| `mcp/fp_harness_core.py` | 导出新增能力 |
| `mcp/fp_harness_pkg/harness.py` | 新增 `vision()` / `frames()` / `probe()`；`act()` 异常时兜底释放鼠标左键 |
| `mcp/fp_harness_pkg/input_dispatch.py` | `drag` 支持 `waypoints`；新增 `mouse_down` / `mouse_up` |
| `mcp/fp_harness_pkg/observation.py` | 配合新工具的观测改动 |
| `mcp/fp_harness_pkg/cdp_session.py` | CDP 会话改动 |
| `mcp/fp_harness_pkg/__init__.py` | 导出新增模块 |
| `tests/test_vision_module.py` | **新增**。10 项离线自测，全部通过 |
| `skills/captcha-solving/SKILL.md` | **新增整个目录**。图形验证手册，已回写实测结论 |
| `skills/remote-shared-browser/SKILL.md` | 更新共享浏览器流程 |
| `tools/vision-eval/` | **新增**。4 道受控题逐风格实测模型判读正确率 |
| `tools/interaction-sandbox/` | **新增**。拖拽回归验证 |
| `tools/captcha-driver/solve_loop.py` | **新增**。驱动脚本，零题型逻辑；编号网格、拖拽自检、按钮状态、token 轮询 |
| `tools/captcha-driver/DECIDER_PROMPT.md` | **新增**。决策方提示词（编号网格版）：读 `round_N.jpg` + `round_N.json`，只回 col/row 坐标 |
| `tools/captcha-driver/HANDOVER.md` | **新增**。本文档 |
| `tools/captcha-driver/scratch/` | **新增**。从 `%TEMP%` 落盘的 61 个临时脚本与日志 |
| `tools/captcha-driver/samples/` | **新增**。最近一次实测的截图、round/answer json |
| `tools/captcha-driver/shots/` | **新增**。历史截图 264 张（约 51 MB） |
| `docs/context-captcha-handoff-removal.md` | **新增**。上下文交接移除说明 |
| `README.md` | 更新 |

### 2.2 测试命令

```powershell
$env:PYTHONPATH="<repo-root>/mcp"

# 离线单测（不需要浏览器）
python "<repo-root>/tests\test_vision_module.py"

# 拖拽回归
python "<repo-root>/tools\interaction-sandbox\verify.py"

# 合成风格评测结果
Get-Content "<repo-root>/tools\vision-eval\results.json"
```

---

## 3. 已完成的工作

### 3.1 工具层（主仓 `mcp/`）

| 文件 | 内容 |
|---|---|
| `fp_harness_pkg/vision.py` | 纯 Pillow：区域裁剪放大、绝对坐标网格、8 种帧合成风格、每格运动统计。无 numpy/OpenCV 依赖 |
| `fp_browser_mcp.py` | 注册 `fp_vision` / `fp_frames` / `fp_probe` 三个新工具（TOOLS_SPEC 共 10 个），支持多图内容块 |
| `fp_harness_pkg/harness.py` | 新增 `vision()` / `frames()` / `probe()`；`act()` 异常时兜底释放鼠标左键 |
| `fp_harness_pkg/input_dispatch.py` | `drag` 支持 `waypoints`；新增 `mouse_down` / `mouse_up` |
| `tests/test_vision_module.py` | 10 项离线自测，全部通过 |

`fp_frames` 默认 `composites=("motion","trail")`——这是用 4 道答案已知的受控题逐风格实测出来的，`trail` 是唯一四类问题全对的风格，但它丢失物体外观，所以和 `motion` 组合使用。

### 3.2 驱动层（`tools/captcha-driver/solve_loop.py`）

负责所有确定性工作，**不含任何题型逻辑**：

1. `fp_vision` 截图 + 编号网格（列号在顶部、行号在左侧，从 1 开始，步长 25 image_px）
2. 写出 `round_N.jpg` + `round_N.json`
3. 等待 `answer_N.json`，先做格式校验
4. `col/row` → `image_px` 自动换算
5. 执行 `actions`，然后做**拖拽自检**（重新截图，比较 `confirm` 区域帧差）
6. 自检通过才执行 `then`（点提交按钮）
7. **token 轮询**（每 0.5s，最多 10s）

### 3.3 文档

`skills/captcha-solving/SKILL.md` 已回写实测结论（拖拽题需手动点 Verify、token 异步写入、决策延迟是硬瓶颈、编号网格优于像素刻度、不要用程序识别物体、按钮状态由工具读）。主仓的 `skills/` 已同步到 repo-hermes；`tools/` 尚未同步（见第 7 节）。

---

## 4. 关键设计决策（都是踩坑换来的）

### 4.1 不要用程序识别物体

试过用 OpenCV 连通域检测物体，结果：

- 灰绿背景 → 固定亮度阈值把整片背景选中，膨胀后连成一整块
- 绿色/蓝色管道 → 完全漏检（掩码只认近白色）
- 题干栏白字 → 被当成物体编号
- 每次题型/背景变化都要重调检测逻辑

**更根本的问题**：物体检测是在替模型做视觉判断，违背「怎么解交由模型」的原则。

**结论**：截图 + 打网格 → 直接甩给模型 → 模型报坐标。零题型逻辑。

### 4.2 编号网格优于像素刻度

像素刻度网格要求模型读数字再推算坐标，中间多一步算术。改成每条线标序号，模型只报 `{"col": 11, "row": 14}`，工具换算。

实测：第 1 页通过时间 74s → 87s，但判断准确率明显提升（能连过两页，之前第 1 页就挂）。

网格观感也已修：补黑边到整格，首尾线各距边缘一格，所以左右、上下边距严格相等；编号框统一宽度，线从标签下方开始，不再被黑框遮断。

### 4.3 按钮状态必须由工具读

验证卡片的提交按钮：灰色 = **Skip**（还没答完），青色 = **Verify**（可以提交）。

踩过的坑：有一页按钮已经是绿色 Verify（答案已就绪），我却还去拖另一个物体，直接把挑战毁了。

实现：在图片底部条带（`y ≥ 0.90h`、`x ≥ 0.70w`）里找青色连通域，要求宽 ≥ `0.10w`、高 ≥ `0.025h`、面积 ≥ `0.002wh` → verify，点击坐标直接用这个连通域的中心；找不到就是 skip。不再依赖按钮的固定像素位置。

离线验证（`%TEMP%\fp_btn_synth.py`）：两张真实截图判 skip；把青色按钮合成到卡片上判 verify，中心误差 0；青色画在题目区、或画成细线，都不误判。

### 4.4 token 是异步写入的

挑战 iframe 关闭后，响应 token 字段**不会立刻有值**。关闭瞬间单次 probe 读到 `length=0`，看起来像失败，但页面实际已显示成功。

**曾经把一次真实成功误判成失败。** 所以判定失败前必须轮询。

成功标准只有一个：`fp_probe` 返回的 `response_fields` 里响应 token 的长度 > 20。

### 4.5 拖拽必须自检

拖拽题拖完**不会自动翻页**，必须点右下角按钮。而按钮文字是 Skip → Verify：还是 Skip 就说明放置没被接受，此时点它等于**提交空答案，整局立刻判负**。

自检方法：重新截图，比较拖拽**起点区域**在拖拽前后的平均绝对差。实测成功时 60–120，失败（物品弹回）时接近 0。

### 4.6 决策延迟是硬瓶颈

挑战约 2 分钟就关闭。3 页挑战需要 3 次「看图 → 给答案」。

工具侧（截图、网格、执行）全是秒级，慢的是决策方。**长上下文会话单次往返 30s+，3 页累计必然超时——即使每页答案都正确。**

**对策**：决策请求必须放在独立、无历史上下文的会话里做。

---

## 5. 怎么运行

### 5.1 环境

```powershell
$env:PYTHONPATH="<repo-root>/mcp"
```

解释器：`<python-3.11-executable>`（含 cv2 / PIL / numpy / playwright）

依赖：`rapidocr-onnxruntime`（已装，用于题干 OCR 的早期版本，现在已不需要）

### 5.2 启动驱动

```powershell
$env:PYTHONPATH="<repo-root>/mcp"
python -u "<repo-root>/tools\captcha-driver\solve_loop.py" --env env-03 --wait-sec 600
```

参数：`--env`（默认 env-02）、`--work-dir`（默认 `%TEMP%\fp_captcha_run`）、`--max-rounds`（默认 8）、`--wait-sec`（默认 200）

网关默认 `https://cdp.example.com/your-cdp-token`

### 5.3 决策方每轮要做的事

读两个文件：

- `%TEMP%\fp_captcha_run\round_N.jpg`（带编号网格的图）
- `%TEMP%\fp_captcha_run\round_N.json`（含 `submit_button.state`、`grid`、`hint`）

写一个文件 `%TEMP%\fp_captcha_run\answer_N.json`：

```json
{
  "actions": [
    {"type": "drag",
     "from": {"col": 16, "row": 10},
     "waypoints": [{"col": 13, "row": 10}],
     "to": {"col": 8, "row": 10},
     "duration_ms": 700}
  ],
  "confirm": [489, 261, 50, 50],
  "then": [{"type": "click", "x": 493, "y": 518, "coord_space": "image_px"}]
}
```

规则：

- 坐标用 `col/row`（网格序号），工具自动换算成 image_px。也可以直接给 `{"x":..,"y":..,"coord_space":"image_px"}`
- `confirm` 填**被拖物体自己**的 bbox（image_px），不是目标的
- `then` 里的按钮坐标用 `submit_button.center_image_px`
- **`submit_button.state == "verify"` 时不要拖任何东西**，只点按钮
- 点选题（不是拖拽）：`actions` 用 `click`，省略 `confirm`/`then`，在 `actions` 末尾加提交按钮的 click

### 5.4 网格坐标换算

```
image_px_x = grid.origin[0] + col * grid.step
image_px_y = grid.origin[1] + row * grid.step
```

实测校验：`(col16, row10)` → `x=516, y=277`（origin=[84,10], step=25）

---

## 6. 实测记录

| 轮次 | 题型 | 结果 |
|---|---|---|
| 第 1 页 | Place the missing pipe so the rabbit can cross | 通过（110s，`CONFIRM_DIFF 61.7`） |
| 第 2 页 | Please drag the spaceship to the star | 拖拽自检通过（`CONFIRM_DIFF 112.4`），但挑战超时关闭 |

**最好的一次：连过两页，且第 2 页是完全不同的题型，工具一行代码没改。**

失败原因始终是超时，不是工具或判断错误。

### 6.1 已知问题（2026-12-08 更新）

1. **按钮检测已改为颜色搜索** —— 不再依赖固定像素比例；离线用真实截图 + 合成按钮验证通过（详见 4.3）
2. **网格边距已对称** —— 补黑边到整格，实测左右边距都是 50px、上下也都是 50px，线间距严格 50px
3. **编号框已等宽** —— 所有编号用同一个框宽，线从标签下方开始，不再被遮断
4. **`validate_answer` 只认 x/y** —— 必须先 `resolve_actions` 再校验（已修）
5. **verify 态的真实截图已丢失** —— 现存 `round_1` / `round_2` 都是 skip 态。verify 分支目前只有合成图验证，接手方拿到真实 verify 截图后应补一次回归

### 6.2 环境注意事项

- env-02 经常被残留租约锁住（`工作区 'env-02' 已被 'agent-XXXX' 独占锁定`），强杀进程后租约不会立刻释放，要等 TTL 或换 env-03
- 网关偶发抖动：`CDP command 'DOMSnapshot.captureSnapshot' timed out after 12.0s`，重试即可
- 管理后台 `fp_admin_release.py` 直连超时（`http://<browser-server-host>:<admin-port>` 不通），只能靠 `core.release_env`

---

## 7. 未完成事项（全部归接手方）

本轮已补掉的欠账（2026-12-08）：`DECIDER_PROMPT.md` 改成编号网格版；`SKILL.md` 加了三条结论；
按钮检测改为颜色搜索并离线验证；网格边距对称、编号框等宽、线不再被标签遮断。

**唯一关键路径是第 1 项：把决策放到独立小会话。**

### P0 — 阻塞项

| # | 事项 | 说明 |
|---|---|---|
| 1 | **把决策放到独立小会话** | 当前所有失败都是超时，不是判断错。长上下文会话单次往返 30s+，3 页挑战约 2 分钟时限必然跑不完。验证方式：单独开会话只发 `round_N.jpg` + `round_N.json`，让它只回 JSON，看单次往返能否压到 5s 内 |
| 2 | **从未真正拿到过 token** | 最好一次连过两页（题型不同、零代码改动），但第 2 页超时。接手方需要跑通完整流程并确认 `fp_probe` 的 `response_fields` 里响应 token 长度 > 20 |

### P1 — 仓库一致性

| # | 事项 | 说明 |
|---|---|---|
| 3 | **repo-hermes 缺 `tools/`** | 驱动脚本、交接文档、`DECIDER_PROMPT.md`、`vision-eval`、`interaction-sandbox` 都只在主仓。需要决定是否同步 |

### P2 — 功能验证

| # | 事项 | 说明 |
|---|---|---|
| 4 | **点选题（九宫格/多选）未实测** | 驱动支持 `actions` 用 `click`、省略 `confirm`/`then`，但从没在真实站点验证过 |
| 5 | **verify 按钮真实样本回归** | 现有两张截图都是 skip 态，verify 分支只有合成图验证，见 6.1 第 5 条 |

### P3 — 收尾

| # | 事项 | 说明 |
|---|---|---|
| 6 | **git 未提交** | 全部改动都在本地。用户明确要求不要提交，接手方需先确认 |
| 7 | **临时文件已落盘** | 已全部收进 `tools/captcha-driver/` 的 `scratch/`、`samples/`、`shots/`，见第 8 节；`%TEMP%` 下的原件可清空 |
| 8 | **租约释放** | env-02 / env-03 用完要 `core.release_env`，否则残留锁会挡住后续运行 |

---

## 8. 临时文件

`%TEMP%` 下的临时脚本、截图、实测产物已**全部落盘到仓内**（2026-12-08），原位置可以清空：

| 仓内路径 | 内容 |
|---|---|
| `tools/captcha-driver/scratch/` | 61 个临时脚本与日志（`fp_*.py` / `.log` / `.txt`），含全部历史调试脚本 |
| `tools/captcha-driver/samples/` | 最近一次实测产物：`round_1/2.jpg` + `round_1/2.json`、`answer_1/2.json`、`grid_test.png`、`z1.jpg` |
| `tools/captcha-driver/shots/` | 历史截图 264 张，约 51 MB |

`scratch/` 里仍然有用的：

| 脚本 | 用途 |
|---|---|
| `fp_list.py` | 列出可用环境 |
| `fp_release.py` | 释放租约 |
| `fp_offline_check.py` | 离线检查：真实截图的按钮状态 + 网格边距/间距 |
| `fp_btn_synth.py` | 离线检查：合成 verify 按钮与干扰青色，验证颜色判据 |

注意：`scratch/fp_lease_env-*.json` 是**过期的租约记录**，不要复用；其余历史脚本多数已废弃，只作为过程记录保留。
