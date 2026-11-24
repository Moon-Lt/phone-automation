---
name: phone-automation
description: 通过 ADB 观察和操作已连接的 Android 手机。用于查询应用包名、读取界面、定位控件、跨页面点击、输入、滚动，以及处理 WebView 和自绘文字。返回可供下一步决策的页面状态和执行证据。
---

# Android 手机自动化

使用本 Skill 目录下虚拟环境中的 `phone-automation`，也可以用安装了本项目的解释器运行 `python -m phone_automation`。一次调用从标准输入读取一个 UTF-8 JSON 对象，标准输出返回一个 JSON 对象。连续操作用 `--serve`，每行一问一答。运行 `--schema` 可取得完整的请求 JSON Schema。环境准备和 Python 接口见 [README.md](README.md)。

## 观察并选择设备

在当前任务目录启动进程，并用 `--artifacts <当前任务目录>/artifacts` 指定截图位置。关闭标准输入可正常结束会话，清理该会话部署的查询 DEX。

1. 发送 `{"action":"list_devices"}`。多台设备时，在 `connect_device` 请求的顶层传入 `serial`。已配对的无线设备可传 `params.address`，值为手机显示的连接地址和端口。
2. 用 `get_page_state` 读取前台包、Activity、屏幕尺寸、可见元素和状态指纹。需要检查完整树时用 `get_ui_hierarchy`，需要查看画面时用 `get_screen`。
3. 从当前页面选取 `resource_id`、`text`、`description` 或 `class_name`。多个字段共同约束同一元素，字符串精确匹配。`description` 对应 Android 的 Content Description。只有视觉描述时可用 `hint`，例如“右上角的蓝色放大镜”。

## 查询应用包名

知道应用名时先用 `query_apps` 拿到实际包名，再把选中的 `apps[].package` 交给 `launch_app`。多设备时显式选择 `serial`，或在 `--serve` 会话中先绑定。

```jsonl
{"action":"query_apps","params":{"name":"设置"}}
{"action":"query_apps","params":{"package":"com.android.settings"}}
{"action":"query_apps"}
```

`name` 精确匹配应用标签或桌面入口标签，忽略两端空白和大小写。`package` 按包名精确反查。两者最多传一个，省略时列出当前 Android 用户的可启动应用。返回 `mode`、`user_id`、`count` 和 `apps`。条目包含 `name`、`package`、`launchable` 和 `launcher_names`。零匹配返回空数组，同名应用会返回多条，请根据包名确认。

独立脚本 `scripts/query_apps.py` 支持 `--name`、`--package` 和 `--serial`。单次调用结束即清理 DEX，`--serve` 在当前设备会话复用同一份 DEX，每次查询仍读取当前 Android 用户的实时包信息。

## 快速定位与导航

已知原生控件 ID 时用 `find_element` 或 `wait_for_element`。原生条件可以在手机端等待。等弹窗消失可用 `wait_until_gone`，也可以把原生选择器传给动作的 `expect.gone`。重复按钮可用 `within` 指定卡片容器及其中的标题。

```jsonl
{"action":"find_element","params":{"selector":{"text":"更多","within":{"resource_id":"com.example:id/card","contains_text":"目标标题"}}}}
{"action":"scroll_to","params":{"container":{"resource_id":"com.example:id/list"},"selector":{"text":"隐私设置"},"direction":"down","max_swipes":5}}
{"action":"wait_until_gone","params":{"selector":{"resource_id":"com.example:id/dialog"},"timeout":5}}
{"action":"open_link","params":{"settings_action":"android.settings.WIFI_SETTINGS"}}
```

`scroll_to` 从当前位置沿指定方向查找，返回命中的目标、滚动次数和执行证据。多个滚动容器时传 `container`。已知应用公开链接可用 `open_link` 的 `uri` 和可选 `package`，支持的 Android 设置入口传 `settings_action`。可用 `expect.element` 指定实际页面特征。

## 执行一个可验证的步骤

先确定动作完成后应该观察到什么。把成功条件放在 `params.expect`。例如，已从当前页面观察到“搜索”，并且预期点击后出现输入框时，可发送下面的请求。

```json
{"action":"tap","params":{"selector":{"text":"搜索"},"expect":{"element":{"class_name":"android.widget.EditText"}}}}
```

填写完整文案、标题或替换搜索词时，首选 `set_text`，用当前页面的资源 ID 定位输入框。它一次写入完整内容，并逐字回读。只有要在光标处追加或替换选区时才用 `input_text`。

```json
{"action":"set_text","params":{"selector":{"class_name":"android.widget.EditText"},"text":"第一行文案\n第二行文案 ★"}}
```

原生控件优先走 UIAutomator2 直接注入。明确不支持时，Skill 会重新确认目标，用 ADB 输入法整段替换。发送前检查 `text_verification.matched` 为 `true`。遇到 `TEXT_NOT_VERIFIED` 或写入回执丢失，先检查当前字段和 `steps`，再决定如何继续。文本写入和点击发送是两个独立动作。

要触发编辑器的搜索、下一项或完成，用 `editor_action`。例如 `{"action":"editor_action","params":{"action":"search","selector":{"resource_id":"com.example:id/search"},"expect":{"element":{"resource_id":"com.example:id/results"}}}}`。它确认目标焦点后只派发一次，并恢复原输入法。

`expect` 支持 `element`、`gone`、`package`、`activity`、`changed`，给出的条件须同时成立。`changed:true` 检查前台结构化页面指纹。对于只更新画布的交互，使用预期出现的文字或图标作为 `expect.element`。指定 `capture:true` 可取得动作前后两张 PNG。

定位器先读取 UIAutomator2。稳定页面缺少目标时才运行本地 OCR，已有控件边界可以限定识别区域。返回的 `source`、`route` 和 `bounds` 标明依据。点击元素句柄时会重新定位。使用坐标点击时请基于最新画面。

`{"action":"get_screen"}` 默认返回缩小的 JPEG、图片 `size`、原屏 `screen_size` 和 `frame`。看清目标后将原样的 `frame` 和这张图片上的 `x,y` 交给 `tap`，原点在左上角。Skill 负责换算屏幕坐标并复查窗口和目标附近像素。读取小字或精确留证时传 `{"action":"get_screen","params":{"preview":false}}` 获取全尺寸 PNG。单次进程之间复用画面时须使用同一任务产物目录。

## 解读反馈并继续

- `verified` 表示已经观察到成功条件。`result.postcondition` 可包含用于确认的元素及其来源。按 `after` 决定下一步。
- `observed_change` 表示页面发生变化，`unverified` 表示效果尚未确认。两者的 `success` 均为 `null`。检查 `steps`、`executed`、`after` 和截图，再决定是否重试。输入文字或提交表单前尤其要检查已产生的效果。
- `failed` 时查看 `error.code`。`POSTCONDITION_TIMEOUT` 可以出现在 ADB 已确认执行之后。`PAGE_LOADING`、`PAGE_UNSTABLE` 或 `PAGE_CHANGED` 时可用 `wait_for_element` 或重新截图观察。`AMBIGUOUS_TARGET` 提供候选控件，补上资源 ID、祖先容器或其他实测属性。
- `DEVICE_DISCONNECTED`、`DEVICE_UNAUTHORIZED` 或 `UI_UNAVAILABLE` 需要处理连接、手机授权或 UI 服务。`VISION_REQUIRED` 附带 `error.details.vision_request`，其中有截图路径、尺寸、`frame`、任务描述和候选控件。请先看图确定目标，再把同一张图的 `frame` 和坐标交给 `tap`。

每个动作结果都有 `trace_id`。单次命令对未验证的动作返回退出码 1，Agent 仍应解析标准输出中的反馈。`--serve` 会继续处理下一行请求。
