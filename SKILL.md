---
name: phone-automation
description: 通过 ADB 观察和操作已授权的 Android 手机。支持原生控件、输入、WebView、自绘内容和本地 OCR。返回可供 Agent 继续决策的页面与执行证据。
---

# Android 手机自动化

使用项目环境里的 `phone-automation`，也可运行 `python -m phone_automation`。按 [README](README.md) 准备环境，参数用 `--schema` 查询。支持本地 `$defs` 和 `$ref` 的客户端可改用 `--schema-compact`。两种导出命令均单独运行。

## 开始会话

在当前任务目录运行 `phone-automation --serve --fast-region-ocr --artifacts ./artifacts`。标准输入输出为 UTF-8 JSONL，每行一问一答，日志走 stderr。保持 ADB 服务、设备序列号和产物目录不变。使用自定义服务时，启动前指定 `ADB_SERVER_SOCKET=tcp:主机:端口`。独立命令可用选择器，引用只在同一会话有效。

1. 用 `{"action":"list_devices"}` 确定序列号，再用 `{"action":"connect_device","serial":"USB_SERIAL"}` 绑定。无线设备可传手机的 `params.address`，若同时传 `serial` 则须一致。换机失败或收到 `DEVICE_REBIND_REQUIRED` 时显式重新绑定，再观察。避免多个 Agent 或不同通道交错操作同一手机。
2. 状态不明时读 `{"action":"device_health"}`。休眠可发 `{"action":"press_key","params":{"key":"WAKEUP"}}`，再检查锁屏。授权缺失或安全锁屏时返回阻塞原因，不无限等待。
3. 用 `{"action":"observe"}` 获取当前应用、`snapshot` 和简洁的 `elements`。需要确认窗口实例时加 `params.require_window=true`，复用后续页面前确认 `window_identity=true`。从中选择唯一目标。若 `omitted` 非零，按已知选择器定位，必要时读取完整树。

## 每一步

明确目标对象、完成条件和允许的副作用，优先复用最近一次可用的 `after`。以下示例中的引用、快照、包名和期望应来自当前任务。

```json
{"action":"tap","params":{"ref":"e2","snapshot":"1234567890abcdef12345678","response":"delta","operation_id":"task-42-step-1","expect":{"package":"dev.phoneautomation.fixture","element":{"resource_id":"dev.phoneautomation.fixture:id/status","text":"Ready"},"changed":true}}}
```

- `tap`、`scroll`、`set_checked`、`set_text`、`input_text`、`editor_action` 可用同一页的 `ref` 和 `snapshot` 代替选择器。引用请求默认返回新紧凑页面。其他动作可指定 `response:"compact"`。
- 引用请求可用 `response:"delta"`。仅当 `after.base` 等于本地快照时，按 ref 删除 `removed`，整行替换或新增 `changed`，采用新 `snapshot` 和页面元数据。如果增量不够小，会直接返回 `elements`，此时整页替换。Python 可调用 `apply_delta(page, result["after"])`。同一 ref 在新页面中可能指向另一个对象。
- 单纯刷新用 `observe`，或传 `format:"delta"` 和上次快照 `since`。遇到 `STALE_SNAPSHOT`、`PAGE_CHANGED`、`observation_invalidated=true` 或断线重连后重新观察，避免沿用旧引用或旧坐标。
- 每个需要去重的动作使用唯一 `params.operation_id`。顶层 `request_id` 只关联消息。回执丢失时，保留原 ADB 服务配置和产物目录，用原序列号查询 `{"action":"get_operation","serial":"USB_SERIAL","params":{"operation_id":"task-42-step-1"}}`。断线也可查询，查询不会换机。更换服务、序列号或回执库后无法沿用原去重范围。
- 相同 ID 和参数重交只返回回执。参数变化会报 `OPERATION_CONFLICT`。原动作执行中可能返回相同 `trace_id`、`operation_state="in_doubt"` 和 `executed=null`。稍后再查，预留记录不会自动过期。`get_operation` 的 `ok` 只表示查询成功。

## 定位和输入

- 用 `query_apps` 查包名，再 `launch_app`。有精确的公开入口可用 `open_link`。优先选择资源 ID，重复卡片用 `within` 限定祖先和标题。父卡片触点被独立按钮占据时，明确指定预期控件。
- 等待出现用 `wait_for_element`，等待消失用 `wait_until_gone`。列表用 `scroll_to` 指定目标、容器、方向、最大滑动次数。确认目标位于该容器内且无遮挡。`timeout` 约束等待或核验阶段，整个请求还可能包含等锁、派发、推理和清理时间。
- 开关用 `set_checked` 指定终态。唯一开关状态已满足时可凭首次读取返回。需要再读一次时加 `params.recheck=true`。
- 整段替换或清空用 `set_text`，追加或替换选区用 `input_text`，搜索或下一项用 `editor_action`。指定目标编辑器，分别核验输入与提交。聚焦后对象变化时重新定位。遇到 `IME_RESTORE_FAILED` 或 `IME_PACKAGE_CONFLICT`，检查实际字段、原键盘和临时组件，避免重复写入。
- 仅在允许对 Android 拼写建议小窗按一次返回键时，才为 `set_text` 启用 `params.recover_editor_popup=true`。运行时只处理同用户、同应用、同 Activity 实例下已识别且遮住原编辑器的建议窗。恢复后仅在原窗口回读，绝不补写。`editor_window_restored=true` 仅说明窗口恢复。遇到 `EDITOR_WINDOW_CHANGED` 时核对原回执和当前页面，不对未知弹窗盲按返回。
- 需要原生详细信息用 `get_page_state(window="active", format="shared")`，先合并 `element_defaults`。完整树用 `get_ui_hierarchy(redact_passwords=True)`。不要公开敏感页面、截图和回执。

```jsonl
{"action":"tap","params":{"selector":{"text":"更多","within":{"resource_id":"demo:id/card","contains_text":"目标标题"}},"expect":{"element":{"resource_id":"demo:id/menu"}}}}
{"action":"set_text","params":{"selector":{"resource_id":"demo:id/search"},"text":"上海天气","response":"compact"}}
{"action":"editor_action","params":{"selector":{"resource_id":"demo:id/search"},"action":"search","expect":{"element":{"resource_id":"demo:id/results"}}}}
```

## 视觉路径

原生树缺少文字时用 `text` 或 `hint`，尽量加 `within` 缩小 OCR 区域。紧凑 JSONL 读取顶层 `error.details`，验证超时时还要检查可用的 `last_observation.details`。收到 `VISION_REQUIRED` 后查看 `vision_request` 中的截图、候选和尺寸。也可用 `get_screen` 或 `read_ocr`。确认原搜索范围内目标唯一，坐标点击必须传该图的 `frame` 和图中目标中心坐标。重复控件加 `frame_guard`，缺少局部锚点时用 `{"action":"get_screen","params":{"strict_page":true}}`。帧失效、控件树不一致或目标不明时停止点击，重新观察。

录屏在同一 `--serve` 会话中调用 `start_recording`，在换机或退出前用原 `recording_id` 调用 `stop_recording`，检查路径、`sha256` 和可能的 `cleanup_error`。任务结束关闭 stdin，检查退出码和 stderr。录屏取回失败时按日志中的远端路径找回文件。

## 判断结果

- 只在 `verified` 且观察确实证明任务终态时继续。优先精确字段、对象范围、`attributes`、可见 `count` 等条件。包名或页面变化单独成立不能证明提交成功。`expect` 中所有条件必须同时成立。仅输入操作可传 `expect.editor`。选区检查限绑定目标的 `input_text`，偏移用 UTF-16。
- `executed` 只描述主操作。true 表示收到派发回执，false 可能已有聚焦步骤，null 表示未知。无须点击的开关可以是 `verified` 且 `executed=false`。
- `observed_change`、`unverified`、`failed` 均要检查 `steps`、`after`、`error.code`、`trace_id`。动作后截图失败单列为 `capture_error`。观察超时仍可能已产生效果。遇到 `in_doubt`、`journal_error` 或仅有派发回执时，先通过独立证据核对结果，不凭 `retryable` 盲目重试，也不换 ID 重发。历史回执没有完整页面，需要重新观察。
