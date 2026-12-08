# 截图与动作驱动实验

`solve_loop.py` 保存题面和编号网格，等待外部提供 `answer_N.json`，校验坐标并调用浏览器动作。它不包含图像语义解题模型；`DECIDER_PROMPT.md` 是配套的人工/模型回答格式。

安装仓库 `mcp/requirements.txt`，配置 `FP_BROWSER_CDP_URL`（或浏览器配置文件）后，可在仓库根目录运行：

```bash
python tools/captcha-driver/solve_loop.py --help
python tools/captcha-driver/solve_loop.py --env env-02 --work-dir /path/to/local-run
```

`FP_CAPTCHA_URL` 控制测试页面；默认是公开演示页。脚本没有内置实际网关凭据，运行目录应保存在本地。`scratch`、`shots` 和 `samples` 不纳入仓库。

这是早期实验驱动：提交按钮的颜色规则仅在已观察过的演示布局下验证；拖后帧差只表示画面变化，不能独立证明答案被接受。驱动不自动调用模型或将截图发送给第三方。生产动态图像合成通过 `fp_frames` 使用，见 [说明](../../docs/motion-compression.md)。`HANDOVER.md` 保留历史实验上下文，其中的本地状态和待办不代表当前分支。
