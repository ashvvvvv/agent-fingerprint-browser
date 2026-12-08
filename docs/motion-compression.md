# 浏览器动态图像合成

`fp_frames` 的默认处理来自本地归档“动态图像合成方案-2026-12-08”，方法名为 `registered_sensitive_outline`。生产实现位于 `mcp/fp_harness_pkg/motion.py`，通过 `vision.py`、`vision_mixin.py` 和 MCP 工具调用。归档中的研究源码保留在 `tools/interaction-sandbox/`。

## 默认输出

一次采集默认 16 帧、目标 30 FPS，输出两张相同尺寸的图：

1. `reference`：一张未改色的原始参考帧，用于识别外观。省略 `reference_index` 时按归档种子 20261207 确定性选择；也可指定从 0 开始的索引。
2. `registered_sensitive_outline`：相邻帧特征跟踪和一致性检查估计镜头平移，对齐到参考帧，再生成低对比度敏感的原色轮廓。被移动露出的边缘用参考像素补齐。

背景从时间中位数附近的一次真实观测像素选择；轮廓等权，重叠时选择对背景对比度较强的原色。合成不调用模型、不识别物体，也不编码方向、时间先后或出现次数。多个轮廓可能来自同一物体。需要方向或频次时应追加采样，不能凭合成图推断。

## 调用与参数

```json
{
  "env_id": "env-01",
  "selector": "#animation",
  "count": 60,
  "fps": 60,
  "reference_index": 7
}
```

`region` 使用整帧 `image_px` 的 x/y/w/h；也可用 `selector` 或 `iframe_contains` 定位区域。`count` 限定 2–120，`fps` 支持 2–60；30 帧 @30 FPS 或 60 帧 @60 FPS 的目标跨度约一秒。兼容参数 `interval_ms`（17–500）与 `fps` 互斥，现在表示包含截图耗时的起始间隔。浏览器可能达不到目标帧率，应读取 `actual_fps`、`max_gap_ms`、`timestamps` 与 `span_ms`。

默认 `backend=auto`：客户端保留同一份 MCP 的 `fp_frames` 入口，发送一次带租约和当前页面 ID 的 HTTP 请求；浏览器服务器通过本机 CDP 连续截图，复用原合成算法，仅返回两张最终图。Codex、Hermes 或其他 MCP 客户端均可使用。只有旧网关不支持此接口（404/405/501）才退回客户端；权限、接管、超时及服务错误不会静默重试。`backend=server` 强制服务器路径，`backend=client` 用于对照诊断。

网关接口为 `POST /{token}/l/{lease_id}/p/{env_id}/frames`，请求体为 `target_id` 加以上采集参数。它要求有效 exclusive 租约，通过现有 WS 代理建立只读采集连接，遵守接管撤销，不切换桌面焦点、不新建页面、不释放调用方租约。每工作区一次采集、全局最多两次、最多 8000 万采样像素，服务端处理上限 80 秒。合成在线程中执行，避免阻塞网关的其他工作区。

返回元数据包括 `backend`、`requested_fps`、`actual_fps`、`capture_ms`、`processing_ms` 和服务器/请求总耗时。截图前的区域定位不计入采样跨度，计入总耗时。时间戳记录截图响应接收时间，实际帧率用单调时钟计算；它不是浏览器显示刷新率，也不保证每张都是不同的渲染帧。

网关镜像需从仓库根目录构建（Compose 已更新）：`docker build -f server/gateway/Dockerfile .`。共享的 Python 采集与合成包直接打进镜像，不依赖客户端电脑上的文件或 SSH。客户端 MCP 也需更新源码并重启进程，才能使用新参数与服务器请求。

输入不再限定 800×400。截图按第一帧尺寸统一 DPR/缩放；输出受 `max_dim` 限制，传 0 可保留尺寸。可选 `grid={"rows":3,"cols":3}` 会在图上加标记，并返回按原始帧差统计的格子能量；镜头移动和天气等背景动画也会影响这些数值。旧 `motion`、`trail`、`energy`、`max`、`min`、`mean`、`first`、`last` 仍可通过 `composites` 显式选择。

服务器优先使用无损 PNG 连续画面流，按目标节奏选取实际收到的帧，并复用截图的缩放与裁剪坐标。静态页面不持续重绘，或浏览器明确不支持此接口时，退回真实截图；权限和接管错误仍直接终止。元数据中的 capture_method 区分 png_stream、screenshot 和混合路径，实际帧率与最大间隔反映最终保留的样本。客户端对照路径继续逐张截图。

## 坐标与限制

两张默认图都使用参考帧的镜头位置；`region_px`、`region_css` 记录区域映射，`output_size` 记录最终图像尺寸。输出图中的局部像素需按输出缩放比例还原到区域，再加区域偏移。图像采集期间内容可能继续移动，执行操作前应重新用 `fp_vision` 确认当前坐标。

`output_to_image_px` 直接给出这个变换：`image_x = offset[0] + output_x * scale[0]`，y 同理。传给 `fp_act(coord_space="image_px")` 的是变换后的整帧坐标。服务端流在静态页面回退到截图时，两者使用一致的整帧缩放、裁剪路径，避免把静态边缘的采样差异当成运动。

稳像仅处理可信的平移；缩放、旋转、运动背景、遮挡和长期覆盖的背景仍可能造成残影。低特征或过小画面可能跳过稳像；每帧是否采纳稳像见 `stats.composition.registration`。

## 验证与复现

`tests/test_registered_motion.py` 用两组自建动画验证生产实现与同一运行环境下的归档算法逐像素一致，并覆盖不同尺寸、低对比度、参考索引、DPR 和区域映射。固定参考帧和低对比度样例要求完全一致；镜头平移样例允许不同 OpenCV 构建带来的少量插值差异（变化像素不超过 0.5%，全图通道平均绝对差不超过 0.05）。`tests/fixtures/motion-compression/` 只包含这两组自建测试帧及预期输出，未包含采集的第三方图片素材。

```bash
python -m pytest tests/ -q
python tools/interaction-sandbox/verify_browser_frames.py
```

第二条需额外安装 Playwright 及其 Chromium，在本地自建页面上验证真实 CDP 截图、拖拽和默认双图输出。研究目录中的历史实验描述其当时方法和结果，不代表生产默认值，也不代表外部服务通过率。大批原始截图、外部素材、压缩包和运行缓存不纳入提交。
