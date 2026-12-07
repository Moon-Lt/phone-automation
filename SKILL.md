---
name: phone-automation
description: 通过 ADB 观察和操作已连接的 Android 手机。用于查询应用包名、读取界面、定位控件、跨页面点击、输入、滚动，以及处理 WebView 和自绘文字。返回可供下一步决策的页面状态和执行证据。
---

# Android 手机自动化

使用本 Skill 目录下虚拟环境中的 `phone-automation`，也可以用安装了本项目的解释器运行 `python -m phone_automation`。一次调用从标准输入读取一个 UTF-8 JSON 对象，标准输出返回一个 JSON 对象。连续操作用 `--serve`，每行一问一答。运行 `--schema` 可取得完整的请求 JSON Schema。环境准备和 Python 接口见 [README.md](README.md)。

## 观察并选择设备

在当前任务目录启动进程，并用 `--artifacts <当前任务目录>/artifacts` 指定截图位置。关闭标准输入可正常结束会话，清理该会话部署的查询 DEX。

1. 发送 `{"action":"list_devices"}`。多台设备时，在 `connect_device` 请求的顶层传入 `serial`。已配对的无线设备可传 `params.address`，值为手机显示的连接地址和端口。
2. 日常观察可发送 `{"action":"get_page_state","params":{"window":"active","format":"shared"}}` 读取活动窗口。每个元素先继承返回的 `element_defaults`（省略时为空），再叠加自身字段。要同时查看多个窗口时用 `window:"all"`。省略参数会返回全窗口摘要和逐元素完整属性。活动窗口模式不可用时返回 `ACTIVE_WINDOW_UNSUPPORTED`。需要完整树时用 `get_ui_hierarchy`，需要画面时用 `get_screen`。
3. 需要分享完整树时，可用 `{"action":"get_ui_hierarchy","params":{"redact_passwords":true}}` 清空 XML 中标记为密码的节点文本。默认调试输出保留设备返回的原始 XML。
4. 从当前页面选取 `resource_id`、`text`、`description` 或 `class_name`。多个字段共同约束同一元素，字符串精确匹配。`description` 对应 Android 的 Content Description。只有视觉描述时可用 `hint`，例如“右上角的蓝色放大镜”。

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

原生控件优先走 UIAutomator2 直接注入。用 `within` 填写重复卡片时，Skill 在设备写入和回读时均按该卡片定位。若原生选择器无法表达卡片与编辑器的关系，返回 `EDITOR_SCOPE_UNSUPPORTED`。可重新观察并选用能唯一标识该编辑器的原生条件。未指定容器的原生写入明确不支持时，Skill 会重新确认目标，用 ADB 输入法整段替换。发送前检查 `text_verification.matched` 为 `true`。遇到 `TEXT_NOT_VERIFIED` 或回执丢失，先检查当前字段和 `steps`。文本写入和点击发送是两个独立动作。

追加文字或触发搜索、下一项、完成时，显式指定 `selector` 可绑定目标原生编辑器的输入连接。指定卡片时同时加 `within`。例如 `{"action":"editor_action","params":{"action":"search","selector":{"resource_id":"com.example:id/search"},"expect":{"element":{"resource_id":"com.example:id/results"}}}}`。Skill 临时使用随附的输入法组件，重新核对焦点及选择器后只在原连接上提交一次，再恢复原输入法。焦点切换使连接失效时先重新定位；回执未知时检查页面后再决定下一步。省略选择器表示对当前焦点操作。

`expect` 支持 `element`、`gone`、`package`、`activity`、`changed`、`attributes`、`count` 和 `editor`，给出的条件须同时成立。开关等原生控件可用 `attributes` 检查 `checked`、`selected`、`enabled` 或 `focused`。列表计数表示当前可见控件树中、可选容器范围内的匹配数。带 `selector` 的 `input_text` 可用 `editor.text` 检查完整文本，并成对提供 `selection_start` 和 `selection_end` 检查 UTF-16 光标或选区位置。该位置来自同一目标输入连接，读取失败时保持未确认。`changed:true` 检查前台结构化页面指纹。对于只更新画布的交互，使用预期出现的文字或图标作为 `expect.element`。指定 `capture:true` 可取得动作前后两张 PNG。

定位器先读取 UIAutomator2。稳定页面缺少文字时，可用 `text` 或 `hint` 加 `within`，将 OCR 限在唯一容器内。混合了原生标签和自绘内容的滚动列表也可用 `scroll_to` 在当前可见区域查找。需要加速局部识别时，启动命令可加 `--fast-region-ocr`。返回的 `source`、`route` 和 `bounds` 标明定位依据。元素句柄点击前会重新定位，坐标点击请依据最新画面。

`{"action":"get_screen"}` 默认返回缩小的 JPEG、图片 `size`、原屏 `screen_size` 和 `frame`。看清目标后将原样的 `frame` 和这张图片上的 `x,y` 交给 `tap`，原点在左上角。Skill 换算坐标并复查窗口和触点附近像素。对外观相同的卡片按钮，在 `tap.params` 加 `frame_guard`，例如 `{"resource_id":"com.example:id/open","within":{"resource_id":"com.example:id/card","contains_text":"商品 A"}}`。只有容器能原生定位时可只给 `within`。若要求整页结构与截图时一致，截图前传 `{"action":"get_screen","params":{"strict_page":true}}`，之后直接用该 frame 点击。全尺寸 PNG 使用 `preview:false`。单次进程之间复用画面时须使用同一任务产物目录。

## 任务级执行方法

对原生复选框或开关，使用 `set_checked` 表达目标状态，例如 `{"action":"set_checked","params":{"selector":{"resource_id":"com.example:id/notifications"},"checked":true}}`。选取切换前后均有效的资源 ID；重复项加 `within`。如果已经满足，`status:"verified"` 和 `executed:false` 表示零次点击。读取不到唯一且可核实的开关时，重新观察页面后再决定下一步。

需要点击 OCR 读到的文字时，用同一次 `read_ocr` 返回的 `frame` 及目标 `bounds` 中心的原图坐标调用 `tap`，同时传入期望的页面结果。在窗口或触点附近像素变化而返回 `PAGE_CHANGED` 后，重新观察并确认目标。

需要录制实际操作时，先进入要演示的页面，再在同一 `--serve` 进程内发送 `{"action":"start_recording","params":{"max_seconds":60}}`。保存响应中的 `result.recording_id`，照常操作并验证结果。用 `stop_recording` 和同一 ID 结束录制，读取返回的本机 `path`。指定 `--artifacts` 将视频放进当前任务目录。录屏依赖手机上的 `screenrecord` 和电脑 PATH 中的 `ffprobe`，输出为无声 MP4。

对需要改变设备状态的任务，先建立一份基线记录，再执行一次动作。

1. 明确业务对象、允许的幂等情况、预期终态和禁止的副作用。记录当前 Android 用户、前台 Activity、目标范围、关键文本、checked 值、计数或选区。
2. 选择最强定位。优先使用 resource_id、within 和 contains_text 的组合。重复卡片按钮使用 frame_guard，显式编辑器操作使用 selector，自绘内容使用限定容器的 OCR。
3. 把成功条件写成业务后置条件。新增条目、目标文本、checked 值、限定域计数或独立应用记录比单独的 package、activity 或 changed 更强。
4. 派发一次后先看 executed、status、steps 和 trace_id。executed=true 只表示动作已派发，不能替代业务确认。回执未知时不要重发，先读取业务状态。
5. 优先复用动作结果中的 after。页面变化、回执未知、超时或选择器依赖变化时再读取新页面。每次重读都保留原目标范围和用户上下文。
6. 用独立事实核对对象和效果。优先应用日志、业务 ID、精确字段值或限定域计数。页面提示可以作为辅助证据，并在结果中记录 source、scope、before 和 after。
7. 将结果分为已验证、已派发未确认、观察到页面变化和未派发。只在业务后置条件成立时把任务标记为完成。
8. 测试至少包含无效果点击、同名对象、焦点切换、幂等终态、后台同步、虚拟列表和回执丢失。记录每种反例的分母、实际副作用和恢复成本。

after 可作为下一步的最近观察，能减少重复 JSON 请求和完整树解析。需要公开或长期保存页面时使用 format=shared，需要调试密码字段时明确选择 XML 脱敏模式。任务评测应分别统计完成率、误报率、错对象副作用、未确认比例、总耗时、请求数和响应字节。
## 解读反馈并继续

- `verified` 表示已经观察到成功条件。`result.postcondition` 可包含用于确认的元素及其来源。按 `after` 决定下一步。
- `observed_change` 表示页面发生变化，`unverified` 表示效果尚未确认。两者的 `success` 均为 `null`。检查 `steps`、`executed`、`after` 和截图，再决定是否重试。输入文字或提交表单前尤其要检查已产生的效果。
- `EDITOR_IDENTITY_UNCONFIRMED` 表示已观察到请求的页面结果，但同位置的编辑器已无法确认为原卡片内的编辑器。先检查 `executed` 和实际业务对象。
- `failed` 时查看 `error.code`。`POSTCONDITION_TIMEOUT` 可以出现在 ADB 已确认执行之后。`PAGE_LOADING`、`PAGE_UNSTABLE` 或 `PAGE_CHANGED` 时可用 `wait_for_element` 或重新截图观察。`AMBIGUOUS_TARGET` 提供候选控件，补上资源 ID、祖先容器或其他实测属性。
- `DEVICE_DISCONNECTED`、`DEVICE_UNAUTHORIZED` 或 `UI_UNAVAILABLE` 需要处理连接、手机授权或 UI 服务。`VISION_REQUIRED` 附带 `error.details.vision_request`，其中有截图路径、尺寸、`frame`、任务描述和候选控件。请先看图确定目标，再把同一张图的 `frame` 和坐标交给 `tap`。

每个动作结果都有 `trace_id`。单次命令对未验证的动作返回退出码 1，Agent 仍应解析标准输出中的反馈。`--serve` 会继续处理下一行请求。
