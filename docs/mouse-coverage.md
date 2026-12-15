# 网页鼠标操作覆盖

目标是让 agent 完成常见网页操作，并能区分“发出了事件”和“页面确实完成了操作”。CDP 网页动作不会控制操作系统的桌面或系统弹窗。

| 场景 | 当前能力 | 结果怎么核对 |
| --- | --- | --- |
| 移到控件上、单击、双击、右击 | `hover`、`click`、`double_click`、`right_click` | 读取新快照；网页自带菜单可按页面控件继续；Chrome 的原生菜单不在网页树里 |
| 多选、组合键点击、中键 | 点击加 `modifiers`，或 `middle_click` | 检查选择状态、页面反馈或标签页变化 |
| 文本选择 | 可选文本上双击选词，三击选行或段落（页面样式决定） | 测试页监听真实选区；并非任意从 A 字符拖选到 B 字符 |
| 横向、纵向和双轴滚动 | `scroll`，可指定 CSS 像素增量和具名局部滚动区域 | 用元素状态或页面结果核对；页面可拦截、取整或平滑滚动 |
| 拖动原生横向滑块 | `drag_slider` | 观察控件实际数值 |
| 页面内标记控件拖放、同组普通列表排序 | `drag_to`：标记源/落点，或同一 `sort-group` 的具名 `li` | 必须提供文字 `expect`；失败不自动重放。不合成 HTML5 DataTransfer |
| 网页 alert / confirm / prompt | 对话框出现时返回独立编号；`dismiss_dialog` 只关闭提示或取消，不确认提交 | 使用当前回执里的 `dialog_id`，关闭后重新观察 |
| 系统菜单、桌面文件拖入、系统弹窗、任意画布手势 | 当前网页动作不覆盖 | 需要单独的桌面/应用接口，不能按“页面已完成”回执 |

### 滚轮与具名局部滚动

`scroll` 默认发送一次 `mouseWheel`。`wheel_steps` 仅适用于 `scroll`，取整数 `1–3`（默认 `1`），把同一总 `delta_x`/`delta_y` 拆为多个滚轮事件，供需要连续事件的页面兼容；它不会重复完整距离。用最新观察中的具名区域引用滚动局部容器，例如：

```json
{"type":"scroll","ref":"@e4","delta_y":536,"wheel_steps":2}
```

可确认的局部滚动范围会显示在元素状态中，如 `[scroll-y=当前/最大]`，单位为 CSS 像素；只在浏览器报告了滚动溢出和有效范围时出现。`ROOT_SCROLL` 表示顶层文档，不代表局部容器；未显示局部状态也不能据此断定容器不可滚动。

`[PAGE_STATUS]` 只摘取无障碍树识别到的 `status`、`alert` 或 live region 文本，最多 5 条、每条 160 字符，并且仅在没有合规拦截或对话框时显示。`full_ax: true` 可在 `fp_observe` 中附加最多 40 个去重的可访问名称，可能含屏幕外文字，不是完整页面文本。`fp_act` 只有在 `observe_after` 为 `compact`、`som` 或 `raw` 时返回该摘要；默认 `receipt` 与 `none` 不返回。

### 受限的普通列表排序

除显式标记的拖动源/落点外，`drag_to` 仅允许拖动同组普通有序或无序列表中的两个可见、具名 `li`：`li` 须由页面样式标为 `cursor: grab`，可交互角色为 `listitem`，未禁用、未设原生 `draggable`，并在最新观察中属于同一 `sort-group`。目标还须与源处在同一顶层文档和同一列表父节点；必须提供能表示**新顺序**的文字 `expect`。例如，将「水泵房」拖到「空调机房」前（用最新观察中的两个引用替换）：

```json
{"type":"drag_to","ref":"@e4","target_ref":"@e9","expect":{"accessible_text_equals":"水泵房 → 空调机房 → 配电室"}}
```

动作在两项中心间发送指针事件，并重新核对列表身份和落点；不会合成 HTML5 `DataTransfer`。任意列表、非同组项目、原生拖放、跨框架/窗口、桌面文件或坐标拖动均不支持。原有标记拖放仍要求可观察且可命中的 `data-fp-drag-source` 与 `data-fp-drop-target`；不能用列表排序条件替代这些标记，也不能将标记拖放泛化为任意目标。

避免把原生拖放、应用指针拖放和系统拖放混成一个动作。网站的人机验证不由这些动作代劳。

[鼠标动作测试页](../tests/fixtures/common_mouse_actions.html) · [卡片拖放测试页](../tests/fixtures/pointer_drag_board.html)

对话框设计参考 [Playwright 的对话框指南](https://playwright.dev/docs/dialogs) 和 [Chrome 的 Page 协议](https://chromedevtools.github.io/devtools-protocol/tot/Page/#method-handleJavaScriptDialog)。网页模态框打开时，不继续猜测后面的控件；使用当前编号处理并再次观察，避免把旧指令作用在新弹窗上。

异步结果可用 `expect_timeout_ms` 在期限内重复**读取**结果，不重做点击或拖放。机制参考 [Playwright 的重试断言](https://playwright.dev/docs/test-assertions#auto-retrying-assertions)。

实际速度请测同一个流程：[表单流程延迟基准](form-benchmark.md)。

无需鼠标的复选框、单选项：`{"type":"set_checked","ref":"@e4","checked":true}`。
用最新观察中的原生控件引用。只在实际状态不符、且确认焦点落在正确控件时按一次空格，再读取状态核对；目标已正确则不触发事件。复选框可设 true/false，单选只选 true。混合状态、自绘控件或站点验证不适用。键盘习惯参考 [W3C Checkbox Pattern](https://www.w3.org/WAI/ARIA/apg/patterns/checkbox/)。

如果上一条工具调用已经触发了加载，可用独立的条件等待代替固定延时：
`{"type":"wait_until","expect":{"accessible_text_contains":"Saved"},"expect_timeout_ms":2000}`。
它立即读取，满足就返回；默认 2 秒，最长 8 秒。只读当前标签页，不重做任何输入；
条件未满足、页面切换、出现对话框或检测到人机验证时，批次停在该步，不执行下一步。

`set_checked` 在页面检查通过后并行读取目标控件的 [DOM](https://chromedevtools.github.io/devtools-protocol/tot/DOM/#method-describeNode) 与[局部可访问性树](https://chromedevtools.github.io/devtools-protocol/tot/Accessibility/#method-getPartialAXTree)，省掉一次串行远程往返。聚焦、按键与结果核验仍按顺序进行。若页面切换、出现对话框或读取失败，不发送选择输入。

显式使用 `focus_mode:"element"` 填写普通文本框时，清空和提交之前会重新确认目标焦点。
页面若把焦点移走，后续输入停止，不会自动重新聚焦或重做已发出的操作。
若已进入清空或填写阶段，原输入框可能已改变；先观察，再决定是否继续。

`press` 只接受已知按键名、单个可打印 ASCII 字符，或这些键与不重复修饰键的组合，例如 `Shift+Tab`。
要输入文字请用 `type` 或 `fill`。不支持的按键或写错的组合会在整批预检时返回错误，不会把按键名写进输入框。

主页面通过 `ref` 或 `mark` 点击时，指针移过去后、按下前会重新确认落点。
命中同一控件或可验证的内部子节点才继续；无法确认时返回 `POINTER_TARGET_BLOCKED`，
并报告已完成的点击次数，不自动改坐标重试。适用于普通点击和按指针聚焦的填表动作，不改变坐标点击和 iframe 动作。

主页面的引用点击只向目标移动一次，再核验落点并按下。不会先扫过途中的其他控件。
需要沿用原有显式悬停或坐标动作时，请分别调用 `hover` 或提供坐标；这些动作不变。

重复点击同一文档时，上次滚动偏移只用于提前发起只读落点查询。
每次仍取最新视口；偏移变化就丢弃预读，按新坐标重新做命中检查，再决定发不发点击。

原生单选下拉框也可不用鼠标：`{"type":"move_select","ref":"@e4","select_move":"next","expected_label":"Standard"}`。
可选第一项、最后一项、前一项、后一项（`first/last/previous/next`）。每次最多按一个导航键，
并核对选中的显示标签；已经选中不再动作，结果不符不重试。仅适用于收起的主页面原生单选下拉框，
不是按任意文字查找选项，不适用于自绘菜单、多选框或人机验证。

批次中的点击和悬停必须提供有效格式的目标，否则任何一步都不会发送输入。
纯文本动作不提供目标时仍作用于当前焦点，滚动不提供目标时仍使用视口中心。
控件是否仍存在、坐标是否落在当前视口等依赖页面的检查，在每步动作时完成。

## 自有布局画板内自由落点

对[可编辑画板示例](../tests/fixtures/free_placement_board.html)这类应用，`drag_to` 可同时传
`drop_x_percent` 和 `drop_y_percent`，以画板内容框左上角为原点，分别指定横纵位置（各 1–99，可用小数）。

```json
{"type":"drag_to","ref":"@e4","target_ref":"@e3","drop_x_percent":85,"drop_y_percent":15,"expect":{"accessible_text_contains":"Card at 85 15"}}
```

应用明确声明画板（`data-fp-placement-board` 与 `data-fp-drop-target`）及其直接子卡片
（`data-fp-placement-card` 与 `data-fp-drag-source`）。画板需是同一顶层页面内完整可见的矩形，
落点需是空白画板而非另一个控件。拖动前和松开前都会重新检查落点；失败不自动重放。旧的中心到中心
拖放不变。此能力不是任意网页坐标拖拽，不适用于验证码、跨框架、旋转画板或嵌入内容。
