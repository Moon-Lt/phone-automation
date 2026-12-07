# Phone Automation

[English](README.en.md)

供 Computer Agent 调用的 Android 手机自动化 Skill。Python API 和 JSON 命令行共用同一个运行时。UIAutomator2 负责读控件树，RapidOCR 在本机识别缺失的文字，所有设备操作通过 ADB 执行。默认配置可以离线运行，安装依赖时需要网络或本地包源。

- **读取页面**。按控件 ID、文字或容器定位，必要时对截图运行本地 OCR。
- **执行并核验**。点击、输入或滚动后，通过 `expect` 检查控件、字段内容或页面状态。
- **接入 Agent**。`SKILL.md` 提供调用规则，`--schema` 导出 JSON Schema，`--serve` 通过 JSONL 复用设备会话。

## 实机演示

测试 App 在 Canvas 上绘制 `ORBIT`。控件树里没有对应文字，Phone Automation 从截图识别文字并点击，随后回读到 `Canvas pressed`。

| 识别前的页面 | 点击后的页面 |
| --- | --- |
| <img src="verification/real-device-before.png" alt="测试 App 显示 Ready 和 ORBIT" width="216"> | <img src="verification/real-device-after.png" alt="测试 App 显示 Canvas pressed" width="216"> |

该次演示在一台通过 USB 连接的 Android 12 手机上完成。还覆盖了原生控件、输入、滚动、离线 WebView 和视觉请求交接。[实机验收报告](verification/ACCEPTANCE.md)

## 安装与首次读取

需要 Python 3.10 或更高版本、PATH 中的 Android SDK Platform-Tools，以及开启 USB 调试并允许当前电脑连接的 Android 手机。以下命令在项目根目录运行。仓库中的 `SKILL.md` 可作为支持该格式的 Agent 的 Skill 入口。能够启动本地进程的其他 Agent 可以直接使用 JSON 接口。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install .
adb devices -l
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
'{"action":"list_devices"}' | .\.venv\Scripts\python.exe -m phone_automation
```

Linux 和 macOS 使用 `.venv/bin/python`。开发和测试使用 `python -m pip install -e ".[test]"`。拿到 Release 的 wheel 后，也可用 `python -m pip install ./phone_automation-0.2.0-py3-none-any.whl` 安装。普通原生控件定位无需加载 OCR 模型，RapidOCR 的中文、英文识别模型随依赖包安装。UIAutomator2 首次读取会通过 ADB 部署其服务。整段填写首选 `set_text`。追加文字或触发编辑器动作时，显式选择器使用随包提供的专用输入法。面向当前焦点的 Unicode 输入可使用 UIAutomator2 的输入法。

确认设备已连接后，用 `{"action":"get_page_state","params":{"window":"active","format":"shared"}}` 读取活动窗口，或直接用 `python -m phone_automation --schema` 查看接口。

### USB、无线和多设备

`list_devices` 返回所有序列号及 `device`、`offline`、`unauthorized` 等状态。仅连接一台设备时可省略序列号，多设备时显式选择。在 `--serve` 会话中绑定一次即可，独立进程可在每个请求顶层指定 `serial`。

```json
{"action":"connect_device","serial":"USB_SERIAL"}
```

Android 11 及以上的无线调试使用手机设置页显示的配对端口和连接端口。首次在终端执行 `adb pair HOST:PAIR_PORT`，按提示输入手机显示的配对码。然后将实际连接端口交给 Skill。已建立的传统无线 ADB 连接也可按序列号选择。

```json
{"action":"connect_device","params":{"address":"192.0.2.8:37901"}}
```

## JSON 工具接口

### 录制一段可回读的操作

手机需要提供 Android `screenrecord`，电脑需要能从 PATH 调用 FFmpeg 的 `ffprobe`。在同一个 Python 会话或 JSONL `--serve` 会话内启动录制、操作并停止。下面的例子适用于测试 App 已显示 `Ready` 和画布文字 `ORBIT` 的页面。

```python
from phone_automation import connect_device

with connect_device(artifacts="artifacts") as phone:
    recording = phone.start_recording(max_seconds=60)
    try:
        observation = phone.read_ocr()
        (word,) = [row for row in observation["elements"] if row["text"] == "ORBIT"]
        left, top, right, bottom = word["bounds"]
        result = phone.tap(
            x=(left + right) // 2, y=(top + bottom) // 2,
            frame=observation["frame"],
            expect={"element": {"text": "Canvas pressed"}},
        )
        print(result["status"], result["trace_id"])
    finally:
        video = phone.stop_recording(recording_id=recording["recording_id"])
        print(video["path"], video["duration_seconds"])
```

视频录下设备实际显示的画面。停止时会完整解码视频流，回执中的 `frame_count` 是解码帧数，`path` 指向本机 MP4。同一会话内重复停止同一 ID 可再次取得回执。到达设定时限后也要调用停止接口取回文件；重新绑定设备前先停止并保存。

### 操作列表

`phone-automation --schema` 输出 Draft 2020-12 JSON Schema，含每种操作的参数、必填项、枚举和边界。`phone-automation` 读取一份 JSON，`phone-automation --serve` 按行处理多份 JSON 并复用设备连接和 OCR 实例。`request_id` 可用于匹配请求和响应。标准错误输出日志，`--verbose` 增加 ADB 操作名称与耗时。

| 操作 | `params` 中的主要字段 | 返回值或验证行为 |
| --- | --- | --- |
| `list_devices`、`connect_device` | 可选 `address` 用于无线连接 | 设备清单或绑定结果 |
| `get_device_info`、`get_current_app` | 无 | 型号、系统版本、屏幕尺寸，或前台包和 Activity |
| `query_apps` | 可选 `name` 或 `package`，最多一个 | 应用名与包名互查，省略过滤时列出可启动应用 |
| `get_screen` | 可选 `scale`、`quality`、`strict_page`，原图传 `preview:false` | 默认返回缩放 JPEG，含 `frame`、图片 `size` 和原屏 `screen_size`；严格模式把活动窗口指纹绑定到 frame |
| `get_ui_hierarchy` | 可选 `redact_passwords` | 完整 XML 与元素列表；传 `true` 时清空 XML 中密码节点的 `text`，默认保留原始 XML |
| `get_page_state` | 可选 `window`（`all`、`active`）与 `format`（`full`、`shared`） | 窗口摘要，默认 `all` 和 `full` |
| `find_element`、`wait_for_element` | `selector`，等待时可传 `timeout` | 唯一可见元素、边界、属性和定位路径 |
| `wait_until_gone` | 原生 `selector`，可选 `timeout` | 手机端等目标消失，返回 `gone:true` |
| `read_ocr` | 无 | 返回整屏 OCR 行、置信度、坐标、截图和同一张原图的 `frame`，可交给 `tap` 核验点击 |
| `set_checked` | 原生 `selector`、布尔值 `checked`，可选 `expect` | 核对唯一控件的状态。已满足时返回 `verified`、`executed:false`；需要切换时点击一次并回读 |
| `start_recording`、`stop_recording` | 启动可传 `max_seconds`（默认 60，1–180）；停止传启动返回的 `recording_id` | 在同一设备会话中录制无声 MP4，停止后返回本机文件路径、时长、画面尺寸和字节数 |
| `tap` | `selector` 或一对 `x`、`y`，坐标可带 `frame` 和 `frame_guard` | 绑定截图时校验设备、窗口和局部像素，自动换算坐标；`frame_guard` 可同时校验原生控件、祖先范围与触点位置 |
| `set_text` | `text`，可选 `selector` | 填写或替换整个目标字段并逐字核验。传空字符串可清空 |
| `input_text` | `text`，可选 `selector` | 在目标字段的光标处插入，或替换当前选区 |
| `swipe`、`scroll` | `start`、`end`，或 `direction` 与可选容器 `selector` | 滑动或向指定内容方向滚动，可设 `duration_ms` |
| `scroll_to` | 目标 `selector`，可选 `container`、`direction`、`max_swipes`、`timeout` | 从当前位置在唯一容器中查找。默认向下，最多 6 次、10 秒。返回命中元素和滑动回执 |
| `editor_action` | `action` 可为 search、next、previous、go、done、send，可选 `selector` | 聚焦编辑器，触发一次输入法语义动作，用 `expect` 核验业务结果 |
| `open_link` | `uri` 或 `settings_action`，可选 `package` | 解析当前用户的公开 Intent，启动匹配的组件并核验前台 |
| `press_key` | `key` | 支持 `BACK`、`HOME`、`RECENTS`、`ENTER`、`TAB`、`DELETE`、`ESCAPE`、`WAKEUP` |
| `launch_app`、`close_app` | `package`，启动可传 `activity` | 核验前台包或 Activity，关闭时检查当前 Android 用户的 stopped 状态 |

点击、输入、滚动和开关等界面动作均可传 `expect`、`timeout` 和 `capture`。`timeout` 单位为秒，动作默认验证 4 秒，`wait_for_element` 默认等待 10 秒。轮询期限与单次 ADB、UI RPC 和 OCR 推理耗时分别计时。ADB 默认每条命令最多等待 10 秒，安装输入法最多等待 60 秒。`get_page_state` 返回最多 50 个有标签或可交互的可见控件，`omitted` 给出其余数量。完整树可由 `get_ui_hierarchy` 获取。

普通页面可使用 `phone.get_page_state(window="active", format="shared")`。活动窗口由 Android 确定，弹窗或输入法取得活动窗口时，返回的控件可能属于它们。旧版服务不支持该查询时返回 `ACTIVE_WINDOW_UNSUPPORTED`。需要同时观察多个窗口时传 `window="all"`。`shared` 把本页相同的控件属性提取到 `element_defaults`，保留元素顺序、空值和布尔值。读取单个元素可用 `{**page.get("element_defaults", {}), **element}`。JSON 与 JSONL 请求回包采用紧凑分隔符。

### 查询应用

Python 中使用 `with connect_device(serial, artifacts=task_artifacts) as phone:` 可在多次查询间共享同一份只读 DEX。退出上下文或关闭 JSONL 会话时清理部署。独立脚本和单次请求仍会在调用结束时清理。每次查询都向当前用户的 PackageManager 读取数据。

可直接给 JSON 接口发送 `{"action":"query_apps","params":{"name":"设置"}}`。Python 接口为 `phone.query_apps(name="设置")`。也可用独立脚本，输出结构与 JSON 接口一致。

```powershell
.\.venv\Scripts\python.exe scripts/query_apps.py --serial USB_SERIAL --name "设置"
.\.venv\Scripts\python.exe scripts/query_apps.py --serial USB_SERIAL --package com.android.settings
.\.venv\Scripts\python.exe scripts/query_apps.py --serial USB_SERIAL
```

返回的 `result` 包含查询 `mode`（`name`、`package` 或 `launchable`）、当前 `user_id`、匹配 `count` 以及 `apps` 数组。名称来自手机上的应用标签和桌面入口标签，名称查询会保留全部同名结果。反查也支持已安装但没有桌面入口的包。可启动清单按 Android `MAIN` / `LAUNCHER` 入口判定，每个包返回一次。`APP_QUERY_FAILED` 表示查询未完成，`APP_QUERY_ASSET_MISSING` 表示安装缺少 DEX，`APP_QUERY_INVALID_RESPONSE` 表示设备返回格式异常。

运行时经 `adb push` 将 `assets/package-query.dex` 放到设备的临时目录并设为只读，再通过 `app_process` 调用 Android `PackageManager`。普通已授权 ADB shell 即可运行。DEX 随 Python 包一起交付。需要重建时，用 JDK 17 和 Android SDK 35 运行 `python scripts/build_package_query.py <SDK目录>`，默认使用 Build-Tools 35.0.0，以 API 23 为最低编译目标。

## Python 调用

```python
from phone_automation import connect_device

phone = connect_device()  # 多台设备时传 serial="..."
print(phone.get_current_app())

# 假设当前页面有“搜索”按钮，点击后出现唯一的原生输入框。
search = phone.find_element(text="搜索")
result = search.click(expect={"element": {"class_name": "android.widget.EditText"}})
if result["success"] is True:
    field = phone.wait_for_element(class_name="android.widget.EditText", timeout=5)
    result = field.set_text("上海天气")
print(result)
```

`phone.execute_action("tap", selector={...}, expect={...})` 是通用动作入口。定位或读取失败会抛出 `PhoneError`，用 `exc.as_dict()` 获取原因及视觉请求。变更动作返回结果字典，为未执行、已执行和执行回执丢失分别保留 `executed=false`、`true`、`null`。仅 `status=verified` 时 `success=true`。给定的预期条件检查最终状态，若还要求状态发生变化，可同时传 `changed:true`。未提供业务条件的点击、返回或滑动，最多报告已观察到稳定的页面变化。

一次点击可组合 `{"package":"dev.example","element":{"text":"结果"}}` 作为成功条件。OCR 或视觉验证会附带识别到的目标和画面。原生路径按需截图，显式 `capture:true` 会保存操作前后的画面。

`set_text` 默认通过 UIAutomator2 直写。用 `within` 指定卡片时，设备写入与回读均保留容器条件。支持按容器属性定位，或由容器内的标题定位到同父分支中的编辑器。设备无法表达复杂层级、仅能视觉定位编辑器，或原生写入明确不支持时，限定范围的请求返回 `EDITOR_SCOPE_UNSUPPORTED`。省略 `within` 的请求可在重新确认目标后使用 ADB 输入法回退。中文、多行和 Emoji 均走同一套回读验证，`steps[].method` 给出实际派发方式。即使提供了 `expect`，也要在目标编辑器读到完整值才会验证通过。编辑器消失或文字截断时，检查 `executed`、`steps` 和 `text_verification` 后再继续。

显式传 `selector` 的 `input_text` 与 `editor_action` 使用 `assets/bound-input.apk`（`dev.phoneautomation.boundime`）。Skill 先取得当前 Android 编辑连接的一次性凭据，再核对原选择器、卡片范围和焦点。文字插入与替换选区由该连接的 `commitText` 执行，搜索或下一项使用 `performEditorAction`。编辑连接变更、重启或过期后，该凭据失效。输入法回执表示提交情况，效果确认仍取决于字段回读或请求的业务条件。若应用原位更换业务对象且复用同一个输入连接，业务归属还需要应用自身的身份信息。省略 `selector` 保留当前焦点语义。

使用专用输入法后会恢复原选择和启用状态，并清理本次临时安装。若设备已有同包名、不同 APK，会返回 `IME_PACKAGE_CONFLICT`。该组件无网络权限，其控制广播需要 Android 的 `DUMP` 权限。Android 6–9 的旧式输入法命令仅在可确认的单用户主用户环境使用。重建专用组件可用 JDK 17 和 Android SDK 35 执行 `python scripts/build_bound_input.py <SDK目录>`，重建会生成新的签名及 APK 哈希。

### 错误处理

错误对象包含 `code`、`message`、`retryable` 和 `details`。`retryable` 表示原因可能恢复。决定下一步时还须检查 `executed` 和 `steps`。跟踪记录包含实际点击位置、滑动起止点或输入字符数。

| 错误码 | Agent 的后续动作 |
| --- | --- |
| `ADB_NOT_FOUND`、`DEVICE_DISCONNECTED`、`DEVICE_UNAUTHORIZED`、`WIRELESS_CONNECT_FAILED` | 检查 Platform-Tools、目标序列号、设备授权或无线配对状态，再绑定设备 |
| `DEVICE_BUSY`、`UI_UNAVAILABLE`、`UI_INVALID_HIERARCHY` | 等待当前动作结束，或检查设备上的 UI 服务，再读取页面 |
| `PAGE_LOADING`、`PAGE_UNSTABLE`、`PAGE_CHANGED`、`WAIT_TIMEOUT` | 检查最近观察，重新等待或定位目标 |
| `ELEMENT_NOT_FOUND`、`AMBIGUOUS_TARGET`、`ELEMENT_DISABLED`、`OUT_OF_BOUNDS` | 根据候选、当前控件状态或最新屏幕尺寸调整请求 |
| `NO_FOCUSED_EDITOR`、`NOT_EDITABLE`、`IME_UNAVAILABLE`、`IME_INPUT_FAILED` | 重新检查目标编辑器、键盘与已输入内容。`IME_RESTORE_FAILED` 的 `previous_ime` 标明应恢复的输入法 |
| `TEXT_NOT_VERIFIED`、`UI_RPC_ERROR` | 检查写入回执与目标字段的实际内容，确认后再执行发送等后续动作 |
| `ADB_TIMEOUT`、`ADB_RECEIPT_LOST`、`NO_CONFIRMATION`、`POSTCONDITION_TIMEOUT` | 检查回执、页面与截图，分别判断命令是否送达、请求的效果是否已经出现 |
| `FRAME_UNAVAILABLE` | 在同一个任务产物目录里重新获取截图 |
| `EDITOR_IDENTITY_UNAVAILABLE`、`EDITOR_SCOPE_UNSUPPORTED` | 重新观察并匹配能确认焦点和归属的原生编辑器；检查设备是否支持按该范围派发 |
| `EDITOR_IDENTITY_UNCONFIRMED` | 已观察到结果提示，但同窗口、同位置的编辑器已无法确认原归属；检查 `executed` 与 `postcondition.editor_scope_confirmed` |
| `IME_PACKAGE_CONFLICT` | 当前用户已安装同名但内容不同或无法核验的输入组件，检查包的来源 |
| `SCROLL_END`、`SCROLL_LIMIT` | 查看最后一屏和滚动次数，确认目标容器、方向及剩余范围 |
| `USER_UNAVAILABLE`、`LINK_UNRESOLVED` | 检查当前 Android 用户和目标链接的应用处理器 |
| `VISION_REQUIRED`、`OCR_UNAVAILABLE`、`VISION_INVALID` | 检查视觉请求或识别器详情。视觉提供器的返回值须符合 `VisionTarget` 接口 |

`expect.attributes` 的形式是 `{"selector": {...}, "values": {"checked": true}}`。`expect.count` 的形式是 `{"selector": {...}, "equals": 3}`，它只计算当前可见树中的原生匹配。`expect.editor` 可以传 `{"text": "完整预期文本"}`，也可以同时传成对的 `selection_start` 和 `selection_end`。选区位置按 Android `InputConnection` 的 UTF-16 code unit 计数，带 `selector` 的 `input_text` 使用临时输入连接读取完整字段和选区。应用自动格式化文本后，核验使用最新观察到的字段值；只有文本与输入连接采样一致时，才采用该次采样的选区位置。`text_verification.matched` 只表示字段回读符合当前验证规则，任务结果仍以最终 `status` 和后置条件为准。

## 感知与执行

页面摘要的 `fingerprint_version:2` 将可见控件与其父节点的关系计入指纹；跨版本保存的指纹应按版本分别比较。判断 `expect.changed` 和基于控件树的消失条件时，空树或缺少前台节点会触发复读，直到取得证据或超时。已能从前后台组件识别出的 Activity 或包切换也可作为页面变化证据。

使用截图点选重复按钮时，可让 `tap` 同时确认截图坐标在指定卡片的唯一控件内。例：`frame_guard={"resource_id":"com.example:id/open","within":{"resource_id":"com.example:id/card","contains_text":"商品 A"}}`。仅有视觉按钮时可只传 `within`。对于没有原生锚点的整个页面，`get_screen(strict_page=True)` 会把当时的活动窗口树与截图绑定。使用该 frame 时，页面内其他控件的结构变化也可能令点击返回 `PAGE_CHANGED`。这两种检查均在 ADB 坐标派发前执行。

查找未暴露在树中的文字时，如果前台有进度条且没有已知目标范围，Skill 会在两次结构与前台像素一致后尝试 OCR。目标区域有独立锚点时，仍可在该区域稳定后直接识别。`loading` 表示单次观测看到了进度条。会话内按图像像素、范围与屏幕尺寸保留最近两条 OCR 结果；区域内容或位置变化后重新识别。

原生 ID 定位在有已知页面时可按选择器复核候选、状态、可见边界与当前窗口。原生等待支持出现和消失，动作的 `expect.gone` 可与其他条件组合。重复的列表项用 `within` 限定祖先容器，可以附加 `contains_text` 识别卡片标题。定位示例见 [SKILL.md](SKILL.md)。

ADB shell 默认使用设备绑定的 adbutils 客户端。设置 `PHONE_AUTOMATION_SHELL_TRANSPORT=cli` 可选择 Platform-Tools 命令行执行，便于对照和适配自定义 ADB 环境。可见动作遇到回执丢失时保留 `steps` 和 `executed`。

截图用 `--artifacts`、Python 的 `artifacts=` 或 `PHONE_AUTOMATION_ARTIFACTS` 归到当前任务。普通任务目录默认使用其 `artifacts` 子目录。从工作区根或 Skill 内直接调用时，默认落在工作区的 `phone-automation-manual/artifacts`。相同内容复用文件。JPEG 预览默认比例 0.5、质量 80。相同任务目录中的后续进程也可以使用同一个 `frame`。

| 当次观察 | 调度行为 |
| --- | --- |
| 原生控件唯一、可见且有有效边界 | 直接返回 UIAutomator2 元素。控件 ID、类型、文本、无障碍描述可以组合 |
| 页面加载或结构持续变化 | 在有限时间内复读控件树。找到目标立即返回，持续未稳定则返回可重试的页面状态 |
| 控件树连续为空，或稳定页面缺少标签 | 捕获同方向的截图，运行本地 OCR。有原生锚点时优先裁剪其边界，并将识别框还原为整屏像素坐标 |
| 同一标签匹配多个位置 | 返回 `AMBIGUOUS_TARGET` 和候选控件 |
| 断连、授权丢失、UI RPC 失败、XML 损坏 | 返回对应错误及可重试信息 |
| OCR 无法确定目标 | 返回包含任务、截图、尺寸与候选元素的 `VISION_REQUIRED`，或调用已注入的视觉提供器 |

OCR 元素对文字和坐标提供证据。资源 ID、控件类型、无障碍描述等约束须由原生节点提供。点击前会复查当前元素的位置，视觉目标还会比对目标区域的像素。动作按设备序列号加跨进程锁，执行后重新读取页面并检查期望结果。超时后保留回执和最后观察，运行时只轮询感知，不会重发点击或文字。

默认 `RapidOcr` 接受置信度至少 0.70 的文本行。自定义 OCR 实现 `OcrEngine.recognize(screen, region)` 并返回整屏坐标。视觉适配器实现 `VisionProvider.locate(request)`，从 `request.screen.png` 和 `request.task` 读取输入，返回 `VisionTarget(description, bounds, confidence)` 或 `None`。运行时接受置信度至少 0.80 且边界完全位于屏内的结果。通过 `connect_device(ocr=..., vision=...)` 注入实现。项目未配置外部模型服务。

按容器找自绘文字时，识别区域限制在容器与可见视口的交集。局部 OCR 默认检测短边为 736 像素。可用 `phone-automation --serve --fast-region-ocr`，或在 Python 中从 `phone_automation.ocr` 导入 `RapidOcr` 并传 `connect_device(ocr=RapidOcr(fast_regions=True))`，把局部短边设为 384 像素。两种模式都以原屏像素返回边界，全屏 OCR 使用 736。切换前可用实际页面的小字、密集列表和同名按钮验证定位效果。

## 工程结构与测试

```text
phone-automation/
  SKILL.md                     Agent 调用说明与错误处理
  README.md / pyproject.toml   安装与构建入口
  src/phone_automation/
    adb.py                     连接、设备信息、截图、按键与输入法
    bound_input.py             为指定编辑器准备输入连接、提交及恢复输入法
    app_query.py               推送 DEX 并返回应用名与包名
    uiautomator.py             只读 UIAutomator2 客户端及 XML 解析
    ocr.py / vision.py         本地识别和可替换提供器接口
    perception.py / models.py  调度、匹配、页面和统一元素描述
    runtime.py / actions.py    执行、验证、公开 Python API
    contract.py / cli.py       请求 Schema 与 JSON/JSONL 接口
    errors.py                  结构化错误与跟踪上下文
  assets/                      包查询 DEX、编辑器输入法 APK 及对应 Android 源码
  scripts/                     应用查询入口及 DEX、APK 重建脚本
  tests/                       离线回归与实机验收脚本
    fixture/                   无网络权限的测试 APK、源码和重建脚本
  verification/                本次实机记录和前后截图
```

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[test]"
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe tests/accept_device.py --serial USB_SERIAL
```

实机脚本使用指定设备的主显示屏。它会临时安装测试 App，点按原生按钮，输入中英文，滑动列表，从自绘画布识字，并通过独立 JSONL 进程点击目标。结束时移除本次安装的测试包，恢复输入法，设备原先休眠时恢复休眠。设备若有安全锁屏需先由持有人解锁。脚本会拒绝覆盖已存在的同名测试包。内置 APK 可直接运行，重建时使用 JDK 17、Android SDK Platform 35 和 Build-Tools 35.0.0，执行 `python tests/fixture/build.py <SDK目录>`。
