# Phone Automation

供 Computer Agent 调用的 Android 手机自动化 Skill。Python API 和 JSON 命令行共用同一个运行时。UIAutomator2 负责读控件树，RapidOCR 在本机识别缺失的文字，所有设备操作通过 ADB 执行。默认配置可以离线运行，安装依赖时需要网络或本地包源。

本项目已在一台小米 M2012K11AC 上完成十项 USB 实机验收，还验证了本地 WebView 页面和视觉请求交接。运行条件、逐项记录及原始截图见 [验收报告](verification/ACCEPTANCE.md)。

## 安装与首次读取

需要 Python 3.10 或更高版本、PATH 中的 Android SDK Platform-Tools，以及开启 USB 调试并允许当前电脑连接的 Android 手机。以下命令在项目根目录运行。仓库中的 `SKILL.md` 可作为支持该格式的 Agent 的 Skill 入口。能够启动本地进程的其他 Agent 可以直接使用 JSON 接口。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[test]"
adb devices -l
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
'{"action":"get_device_info"}' | .\.venv\Scripts\python.exe -m phone_automation
```

Linux 和 macOS 使用 `.venv/bin/python`。仅运行 Skill 时可安装 `python -m pip install .`。普通原生控件定位无需加载 OCR 模型，RapidOCR 的中文、英文识别模型随依赖包安装。UIAutomator2 首次读取会通过 ADB 部署其服务。整段填写首选 `set_text`。当需要通过输入法写入时，Skill 会按需安装 UIAutomator2 自带的输入法，写入后恢复先前的输入法与启用状态。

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

`phone-automation --schema` 输出 Draft 2020-12 JSON Schema，含每种操作的参数、必填项、枚举和边界。`phone-automation` 读取一份 JSON，`phone-automation --serve` 按行处理多份 JSON 并复用设备连接和 OCR 实例。`request_id` 可用于匹配请求和响应。标准错误输出日志，`--verbose` 增加 ADB 操作名称与耗时。

| 操作 | `params` 中的主要字段 | 返回值或验证行为 |
| --- | --- | --- |
| `list_devices`、`connect_device` | 可选 `address` 用于无线连接 | 设备清单或绑定结果 |
| `get_device_info`、`get_current_app` | 无 | 型号、系统版本、屏幕尺寸，或前台包和 Activity |
| `query_apps` | 可选 `name` 或 `package`，最多一个 | 应用名与包名互查，省略过滤时列出可启动应用 |
| `get_screen` | 可选 `scale`、`quality`，原图传 `preview:false` | 默认返回缩放 JPEG，含 `frame`、图片 `size` 和原屏 `screen_size` |
| `get_ui_hierarchy`、`get_page_state` | 无 | 完整 XML 与元素列表，或页面摘要 |
| `find_element`、`wait_for_element` | `selector`，等待时可传 `timeout` | 唯一可见元素、边界、属性和定位路径 |
| `wait_until_gone` | 原生 `selector`，可选 `timeout` | 手机端等目标消失，返回 `gone:true` |
| `read_ocr` | 无 | 主动读取整屏 OCR 行、置信度、坐标和截图 |
| `tap` | `selector` 或一对 `x`、`y`，坐标可带 `frame` | 绑定截图时校验设备、窗口和局部像素，自动将图片坐标换算为原屏坐标 |
| `set_text` | `text`，可选 `selector` | 填写或替换整个目标字段并逐字核验。传空字符串可清空 |
| `input_text` | `text`，可选 `selector` | 在目标字段的光标处插入，或替换当前选区 |
| `swipe`、`scroll` | `start`、`end`，或 `direction` 与可选容器 `selector` | 滑动或向指定内容方向滚动，可设 `duration_ms` |
| `scroll_to` | 目标 `selector`，可选 `container`、`direction`、`max_swipes`、`timeout` | 从当前位置在唯一容器中查找。默认向下，最多 6 次、10 秒。返回命中元素和滑动回执 |
| `editor_action` | `action` 可为 search、next、previous、go、done、send，可选 `selector` | 聚焦编辑器，触发一次输入法语义动作，用 `expect` 核验业务结果 |
| `open_link` | `uri` 或 `settings_action`，可选 `package` | 解析当前用户的公开 Intent，启动匹配的组件并核验前台 |
| `press_key` | `key` | 支持 `BACK`、`HOME`、`RECENTS`、`ENTER`、`TAB`、`DELETE`、`ESCAPE`、`WAKEUP` |
| `launch_app`、`close_app` | `package`，启动可传 `activity` | 核验前台包或 Activity，关闭时检查当前 Android 用户的 stopped 状态 |

所有改变设备状态的操作都可传 `expect`、`timeout` 和 `capture`。`timeout` 单位为秒，动作默认验证 4 秒，`wait_for_element` 默认等待 10 秒。轮询期限与单次 ADB、UI RPC 和 OCR 推理耗时分别计时。ADB 默认每条命令最多等待 10 秒，安装输入法最多等待 60 秒。`get_page_state` 返回最多 50 个有标签或可交互的可见控件，`omitted` 给出其余数量。完整树可由 `get_ui_hierarchy` 获取。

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

`set_text` 默认通过 ADB 上的 UIAutomator2 服务直写。目标明确拒绝直写且可重新确认时，回退到 ADB 输入法整段替换。两条路径都能处理中文、多行和 Emoji，`steps[].method` 记录实际使用的方法。即使提供了 `expect`，`set_text` 也要在同一个编辑器读到完整值才会验证通过。`text_verification` 给出匹配结果和读取来源。若控件替换字符、截断文案或无法确认文字，检查当前字段再继续。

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
| `SCROLL_END`、`SCROLL_LIMIT` | 查看最后一屏和滚动次数，确认目标容器、方向及剩余范围 |
| `USER_UNAVAILABLE`、`LINK_UNRESOLVED` | 检查当前 Android 用户和目标链接的应用处理器 |
| `VISION_REQUIRED`、`OCR_UNAVAILABLE`、`VISION_INVALID` | 检查视觉请求或识别器详情。视觉提供器的返回值须符合 `VisionTarget` 接口 |

## 感知与执行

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

## 工程结构与测试

```text
phone-automation/
  SKILL.md                     Agent 调用说明与错误处理
  README.md / pyproject.toml   安装与构建入口
  src/phone_automation/
    adb.py                     连接、设备信息、截图、按键与输入法
    app_query.py               推送 DEX 并返回应用名与包名
    uiautomator.py             只读 UIAutomator2 客户端及 XML 解析
    ocr.py / vision.py         本地识别和可替换提供器接口
    perception.py / models.py  调度、匹配、页面和统一元素描述
    runtime.py / actions.py    执行、验证、公开 Python API
    contract.py / cli.py       请求 Schema 与 JSON/JSONL 接口
    errors.py                  结构化错误与跟踪上下文
  assets/                      PackageManager 查询 DEX 与 Java 源码
  scripts/                     应用查询入口与 DEX 重建脚本
  tests/                       离线回归与实机验收脚本
    fixture/                   无网络权限的测试 APK、源码和重建脚本
  verification/                本次实机记录和前后截图
```

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe tests/accept_device.py --serial USB_SERIAL
```

实机脚本使用指定设备的主显示屏。它会临时安装测试 App，点按原生按钮，输入中英文，滑动列表，从自绘画布识字，并通过独立 JSONL 进程点击目标。结束时移除本次安装的测试包，恢复输入法，设备原先休眠时恢复休眠。设备若有安全锁屏需先由持有人解锁。脚本会拒绝覆盖已存在的同名测试包。内置 APK 可直接运行，重建时使用 JDK 17、Android SDK Platform 35 和 Build-Tools 35.0.0，执行 `python tests/fixture/build.py <SDK目录>`。
