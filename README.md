# Phone Automation

[English](README.en.md)

供 Computer Agent 调用的 Android 手机自动化 Skill。Python API 和 JSON 命令行共用同一个运行时。UIAutomator2 负责读控件树，RapidOCR 在本机识别缺失的文字，所有设备操作通过 ADB 执行。默认配置可以离线运行，安装依赖时需要网络或本地包源。

- **读取页面**。按控件 ID、文字或容器定位，必要时对截图运行本地 OCR。
- **执行并核验**。点击、输入或滚动后，通过 `expect` 检查控件、字段内容或页面状态。
- **接入 Agent**。[SKILL.md](SKILL.md) 提供调用规则，`--schema` 和 `--schema-compact` 分别导出展开版与精简版 JSON Schema，`--serve` 通过 JSONL 复用设备会话。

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

Linux 和 macOS 使用 `.venv/bin/python`。以下命令中的 `python` 和 `phone-automation` 均指已安装本包的虚拟环境。已有候选 wheel 时可用 `python -m pip install ./phone_automation-0.3.0rc3-py3-none-any.whl` 安装。

普通原生控件定位无需加载 OCR 模型，RapidOCR 的中文、英文识别模型随依赖包安装。UIAutomator2 首次读取会通过 ADB 部署其服务。整段填写首选 `set_text`。定向追加文字或触发编辑器动作时使用随包提供的专用输入法。面向当前焦点的 Unicode 输入可使用 UIAutomator2 的输入法。

确认设备已连接后，用 `{"action":"get_page_state","params":{"window":"active","format":"shared"}}` 读取活动窗口，或直接用 `python -m phone_automation --schema` 查看接口。

## Agent 连续操作

在主机端保持一个 Python 会话，或启动 `phone-automation --serve --fast-region-ocr --artifacts ./artifacts`。设备仍使用 ADB 与 UIAutomator2。无需 Root 或新增手机常驻程序。

下面假设测试 App 刚启动并显示 Idle。先获取页面，再引用其中的 Start 按钮。完成后可直接用 `after` 更新本地页面。

```python
from phone_automation import apply_delta, connect_device

with connect_device("USB_SERIAL", artifacts="artifacts/demo-42") as phone:
    page = phone.observe(require_window=True)
    start, = [e for e in page["elements"]
              if e.get("resource_id") == "dev.phoneautomation.fixture:id/advance"]
    result = phone.tap(
        ref=start["ref"], snapshot=page["snapshot"], response="delta",
        operation_id="demo-42-start",
        expect={"element": {"resource_id": "dev.phoneautomation.fixture:id/status",
                            "text": "Ready"}, "changed": True},
    )
    if result["success"] and result["after"]:
        page = apply_delta(page, result["after"])
    print(result["status"], result["executed"], result["trace_id"])
```

### 引用和回包

- `observe` 返回前台应用的简洁元素行，最多 50 个，`omitted` 表示摘要之外的行数。每个 `ref` 只在同一会话的对应 `snapshot` 有效。下次观察、动作、关闭会话或重建连接后，使用最新快照。引用不包含可直接重放的坐标。
- 需要确认窗口实例时，用 `{"action":"observe","params":{"require_window":true}}`。它要求能识别当前 Android 用户与窗口 ID。设备没有提供相关标识时会返回 `WINDOW_IDENTITY_UNAVAILABLE`。这个选项仅约束本次读取，继续使用动作的 `after` 时请检查 `window_identity`。默认观察允许在部分标识缺失的设备上运行。
- `tap`、`scroll`、`set_checked`、`set_text`、`input_text`、`editor_action` 可用 `ref` 加 `snapshot` 替代 `selector`。运行时重新核实目标所属页面、窗口、用户和位置。控件归属不唯一时改用 `selector.within`。只在支持的单显示屏环境中，引用点击会把窗口复核与点击放入同一条条件命令，未识别的系统格式沿用独立检查。截图模式同样保留条件点击。帧和引用还会绑定系统报告的窗口与 Activity 实例标识，即使布局指纹相同也可拒绝重建前的操作。检查与写入之间仍可能发生 Android 状态变化。回执不明时不会再次点击。
- 引用动作默认返回 `response:"compact"`，其余动作保留原来的完整结果。设为 `compact` 后，`before` 保留页面指纹，`after` 在有观察结果时返回新快照。设为 `full` 可取得详细摘要。只有引用动作能请求 `response:"delta"`。
- 若最后一次观察后连接重建，`observation_invalidated=true` 表示该页面已失效。紧凑和增量回包会返回 `after=null`，请重新 `observe`。动作后截图失败单列为 `capture_error`，原动作回执和核验结果仍保留。
- 可用 `phone.observe(format="delta", since=page["snapshot"])` 刷新页面。当增量不比整页紧凑时，自动返回 `elements` 整页。收到增量时先核实 `base`，按 ref 删除 `removed` 中的项，整行插入或替换 `changed`，使用新的快照键和页面元数据。收到 `elements` 时整页替换。Python 辅助函数 `apply_delta` 完成上述操作。不要将上个页面的引用和新快照拼接使用。

### 无人值守和重复投递

每个需要去重的逻辑动作分配唯一的 `params.operation_id`（1 至 128 字符）。顶层 `request_id` 仅供请求和响应配对。运行时在产生设备副作用前，向当前产物目录的 `operations.sqlite3` 写入预留记录。

**去重范围由回执库、ADB 服务地址和设备序列号共同确定。** 同一范围内重交相同 ID、动作和参数，只返回精简回执，`replayed=true`，没有页面或截图。更改快照、响应模式等参数会得到 `OPERATION_CONFLICT`。更换服务地址、切换 USB 与无线序列号或改用另一个回执库，会进入独立的去重范围。

```json
{"action":"get_operation","serial":"USB_SERIAL","params":{"operation_id":"demo-42-start"}}
```

使用原服务配置、序列号与产物目录，设备断线时也能查询。查询的 `ok` 只说明查到了记录。检查 `result.status`、`executed` 和 `operation_state`。

- `finished` 表示已写入终态，仍可能是未验证或失败。
- 另一进程还在执行时，命中预留的并发请求会得到原 `trace_id`、`in_doubt` 和 `executed=null`。稍后再查。原进程中断且终态未入库时，预留记录不会自动过期。
- 遇到 `journal_error`、未知回执或超时，先核对业务效果，避免换 ID 重发。ADB 无法保证应用端恰好执行一次。回执库只保留摘要和状态。截图、录屏和响应可能包含敏感信息，请保护整个产物目录。

`device_health` 可直接读取唤醒状态、锁屏、用户与连接代次。布尔值为 null 表示无法判断。无额外条件的 `press_key(WAKEUP)` 仅检查并唤醒屏幕，不解除锁屏。只读观察发生可恢复的连接或 UI 错误时，在原设备上最多恢复一次，不重启全局 ADB 或重放写入。跨进程锁按 ADB 服务和序列号保护单次动作。避免通过不同通道交错操作同一部手机。

### JSONL 异常处理

遇到重复键、无效 UTF-8、孤立代理字符或非有限数字时，进程会在派发前返回 `INVALID_JSON`，并继续处理下一行。若第三方驱动产生无法序列化的结果，`RESPONSE_SERIALIZATION_FAILED` 会尽量保留动作状态和回执。此时先核对实际结果。

紧凑与增量动作的完整诊断入口为 CLI 顶层 `error.details` 或 Python 的 `result["error"]["details"]`。JSONL 的 `result.error.details` 只保留空对象，避免重复传送证据。诊断最多列出 5 个候选，过长的字段会通过 `truncated_fields` 标记。OCR 行以 `ocr_sample_count` 汇总。需要详细证据时在原始请求中指定 `response:"full"`，避免为获取日志而重复执行。

### 升级至 0.3.0rc3

更新客户端时重新读取 `--schema`。新增的 `set_checked.recheck` 和 `set_text.recover_editor_popup` 均默认关闭。默认本机 ADB 服务沿用原回执键。使用自定义 ADB 服务时，升级前先核对旧版本的未决操作，避免在新范围内重复写入。旧帧缺少当前可读的设备、用户或窗口实例信息时，重新截图。

### USB、无线和多设备

`list_devices` 返回所有序列号及 `device`、`offline`、`unauthorized` 等状态。仅连接一台设备时可省略序列号，多设备时显式选择。在 `--serve` 会话中绑定一次即可，独立进程可在每个请求顶层指定 `serial`。

```json
{"action":"connect_device","serial":"USB_SERIAL"}
```

Android 11 及以上的无线调试使用手机设置页显示的配对端口和连接端口。首次在终端执行 `adb pair HOST:PAIR_PORT`，按提示输入手机显示的配对码。然后将实际连接端口交给 Skill。已建立的传统无线 ADB 连接也可按序列号选择。

```json
{"action":"connect_device","params":{"address":"192.0.2.8:37901"}}
```

`params.address` 是手机的无线调试地址。若同时指定顶层 `serial`，两者必须一致。会话仅在新设备连接和初始化成功、旧会话清理完成后切换。换机失败后，未指定设备的请求将收到 `DEVICE_REBIND_REQUIRED`。请显式指定序列号或用无线地址重新绑定，再读取页面。此时仍可列出设备或指定原序列号查回执，这两项操作都不会改变绑定。

主机端的 ADB 服务默认为 `127.0.0.1:5037`。使用其他服务时，在连接前设置 `ADB_SERVER_SOCKET=tcp:主机:端口`，或配置 `ANDROID_ADB_SERVER_HOST` 和 `ANDROID_ADB_SERVER_PORT`。设置冲突或格式不受支持时会报错。ADB 命令、UIAutomator2、录屏和帧校验使用同一服务地址。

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

停止时会完整解码视频流，回执中的 `frame_count` 是解码帧数，`path` 指向本机 MP4。同一会话重复停止同一 ID 时，会核对文件大小和 `sha256`，内容变化则报 `ARTIFACT_ERROR`。即使已达录制时限，也要在换机或退出前调用停止接口取回文件。

若视频已保存但设备端清理失败，检查 `cleanup_error` 和 `remote_dir`。关闭会话时会重试清理。若关闭 stdin 时仍无法取回视频，CLI 会保留设备端副本，将路径写入 stderr，并以非零状态退出，不追加 JSONL 行。

### 操作列表

`phone-automation --schema` 输出展开的 Draft 2020-12 JSON Schema。支持本地引用的客户端也可用 `phone-automation --schema-compact`，以单行 JSON 和共享的 `$defs`、`$ref` 描述同一套请求。Python 对应 `phone_automation.contract` 中的 `schema()` 和 `compact_schema()`。

`phone-automation` 默认读取一份 JSON。`--serve` 按行处理多份请求，复用设备连接和 OCR 实例。`--schema`、`--schema-compact` 与 `--serve` 互斥。日志写入 stderr，`--verbose` 增加 ADB 操作名称与耗时。

| 操作 | `params` 中的主要字段 | 返回值或验证行为 |
| --- | --- | --- |
| `observe` | 可选 `require_window`、`format:"compact"`，或 `format:"delta"` 配合 `since` | 新快照或相对最近一次快照的更新 |
| `device_health` | 无 | `awake`、`locked`、`secure`、`user_id`、`connection_epoch` 等 |
| `get_operation` | `operation_id` | 查本地精简回执，断线查询时指定顶层 `serial` |
| `list_devices`、`connect_device` | 仅 `connect_device` 可传无线调试 `address` | 设备清单或绑定结果 |
| `get_device_info`、`get_current_app` | 无 | 型号、系统版本、屏幕尺寸，或前台包和 Activity |
| `query_apps` | 可选 `name` 或 `package`，最多一个 | 应用名与包名互查，省略过滤时列出可启动应用 |
| `get_screen` | 可选 `scale`、`quality`、`strict_page`，原图传 `preview:false` | 默认返回缩放 JPEG，含 `frame`、图片 `size` 和原屏 `screen_size`。严格模式把活动窗口指纹绑定到 frame |
| `get_ui_hierarchy` | 可选 `redact_passwords` | 返回完整 XML 与元素列表。传 `true` 时清空 XML 中密码节点的 `text`，默认保留原始 XML |
| `get_page_state` | 可选 `window`（`all`、`active`）与 `format`（`full`、`shared`） | 窗口摘要，默认 `all` 和 `full` |
| `find_element`、`wait_for_element` | `selector`，等待时可传 `timeout` | 唯一可见元素、边界、属性和定位路径 |
| `wait_until_gone` | 原生 `selector`，可选 `timeout` | 手机端等目标消失，返回 `gone:true` |
| `read_ocr` | 无 | 返回整屏 OCR 行、置信度、坐标、截图和同一张原图的 `frame`，可交给 `tap` 核验点击 |
| `set_checked` | 原生 `selector`、布尔值 `checked`，可选 `recheck`、`expect` | 状态已满足时无需点击。需要切换时点击一次并回读 |
| `start_recording`、`stop_recording` | 启动可传 `max_seconds`（默认 60，1–180），停止传 `recording_id` | 在同一设备会话中录制无声 MP4，停止后返回路径、时长、尺寸、字节数和 `sha256` |
| `tap` | `selector` 或一对 `x`、`y`，坐标可带 `frame` 和 `frame_guard` | 绑定截图时校验设备、窗口和局部像素，自动换算坐标。`frame_guard` 可同时校验原生控件、祖先范围与触点位置 |
| `set_text` | `text`，可选 `selector`、`recover_editor_popup` | 整段替换并逐字核验。传空字符串可清空，可选处理 Android 拼写建议小窗 |
| `input_text` | `text`，可选 `selector` | 在目标字段的光标处插入，或替换当前选区 |
| `swipe`、`scroll` | `start`、`end`，或 `direction` 与可选容器 `selector` | 滑动或向指定内容方向滚动，可设 `duration_ms` |
| `scroll_to` | 目标 `selector`，可选 `container`、`direction`、`max_swipes`、`timeout` | 在唯一容器的可见范围内查找。默认向下，最多滑动 6 次，查找预算 10 秒 |
| `editor_action` | `action` 可为 search、next、previous、go、done、send，可选 `selector` | 聚焦编辑器，触发一次输入法语义动作，用 `expect` 核验业务结果 |
| `open_link` | `uri` 或 `settings_action`，可选 `package` | 解析当前用户的公开 Intent，启动匹配的组件并核验前台 |
| `press_key` | `key` | 支持 `BACK`、`HOME`、`RECENTS`、`ENTER`、`TAB`、`DELETE`、`ESCAPE`、`WAKEUP` |
| `launch_app`、`close_app` | `package`，启动可传 `activity` | 核验前台包或 Activity，关闭时检查当前 Android 用户的 stopped 状态 |

点击、输入、滚动和开关等界面动作可传 `expect`、`timeout` 和 `capture`。`timeout` 取值 0.1 至 120 秒，通常用于动作后的核验，默认 4 秒。`wait_for_element` 和 `wait_until_gone` 默认等待 10 秒。等待和核验阶段的内置读取及连接恢复受剩余时间约束，ADB 建连与协议握手也消耗传输时间。普通 ADB 命令的默认超时为 10 秒，安装输入法为 60 秒。排队等锁、准备和派发动作、已启动的 OCR 或第三方视觉调用、诊断截图及清理均可能增加请求总耗时。

原生开关唯一、触点无遮挡、状态已满足且页面没有加载提示时，`set_checked` 默认可凭本次读取直接返回 `verified`、`executed=false`。传 `recheck:true` 可要求再次读取。附带 `expect` 或 `capture:true` 时也会复核。

```json
{"action":"set_checked","params":{"selector":{"resource_id":"dev.phoneautomation.fixture:id/toggle"},"checked":true,"recheck":true}}
```

普通页面可使用 `phone.get_page_state(window="active", format="shared")`。摘要最多列出 50 个有标签或可交互的可见控件，`omitted` 给出其余数量，完整树可由 `get_ui_hierarchy` 获取。活动窗口由 Android 确定，可能属于弹窗或输入法。旧版服务不支持该查询时返回 `ACTIVE_WINDOW_UNSUPPORTED`。同时观察多个窗口时传 `window="all"`。`shared` 把共同属性提取到 `element_defaults`，读取单个元素可用 `{**page.get("element_defaults", {}), **element}`。

### 查询应用

Python 中使用 `with connect_device(serial, artifacts=task_artifacts) as phone:` 可共享同一份只读 DEX，每次查询仍从当前用户的 PackageManager 读取数据。退出上下文或关闭 JSONL 会话时清理部署。独立脚本和单次请求在调用结束时清理。若出现 `APP_QUERY_CLEANUP_FAILED`，检查错误详情中的设备序列号和远端路径。保留原 Python 会话对象时可再次调用 `phone.close()` 重试清理。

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

一次点击可组合 `{"package":"dev.example","element":{"text":"结果"}}` 作为成功条件。OCR 或视觉验证会附带识别到的目标和画面。原生路径按需截图，显式 `capture:true` 会请求保存操作前后的画面。原生字段回读或视觉查找期间页面可能变化，运行时会在最新观察中一起复核后置条件。

### 文本核验与拼写建议弹窗

`set_text` 默认通过 UIAutomator2 直写。用 `within` 指定卡片时，设备写入与回读均保留容器条件。支持按容器属性定位，或由容器内的标题定位到同父分支中的编辑器。设备无法表达复杂层级、仅能视觉定位编辑器，或原生写入明确不支持时，限定范围的请求返回 `EDITOR_SCOPE_UNSUPPORTED`。省略 `within` 的请求可在重新确认目标后使用 ADB 输入法回退。中文、多行和 Emoji 均走同一套回读验证，`steps[].method` 给出实际派发方式。即使提供了 `expect`，也要在目标编辑器读到完整值才会验证通过。编辑器消失或文字截断时，检查 `executed`、`steps` 和 `text_verification` 后再继续。

默认不关闭弹窗。若允许在写入后对 Android 拼写建议窗口按一次返回键，可仅为本次 `set_text` 开启 `recover_editor_popup`。

```json
{"action":"set_text","params":{"selector":{"resource_id":"dev.phoneautomation.fixture:id/query"},"text":"case_AB","recover_editor_popup":true,"operation_id":"demo-42-query"}}
```

收到写入回执后，运行时在核验预算内短暂观察窗口变化。只有原非密码编辑器具有资源 ID、当前已不可见，且同一用户、应用和 Activity 实例中出现带已知系统建议控件的小窗时，才会在受支持的单显示屏上再次核对焦点并最多按一次返回键。普通对话框、未知弹窗或用户已切换的页面不自动处理。

恢复后只在原窗口重新读取字段并检查 `expect`，不会再次写入。`editor_window_restored=true` 表示已回到原窗口，是否填写成功仍看 `status`。遇到 `EDITOR_WINDOW_CHANGED` 或核验超时，保留原 `trace_id`，检查 `steps` 和当前页面后再决定下一步。

### 绑定输入与键盘清理

显式传 `selector` 或快照引用的 `input_text` 与 `editor_action` 使用 `assets/bound-input.apk`（`dev.phoneautomation.boundime`）。运行时保留聚焦前的草稿信息，取得 Android 编辑连接的一次性凭据后重新核对目标、卡片范围和焦点。聚焦可能已发生，但草稿变化会阻止主提交。未指定目标时，在通过键盘输入前复核当前焦点。

该连接用 `commitText` 插入文字或替换选区，用 `performEditorAction` 触发搜索或下一项。编辑连接变更、重启或过期后，凭据失效。效果确认仍取决于字段回读或业务条件。多个同 ID 输入框中有一个消失时，不能仅用剩余字段的值证明写入成功。若应用原位更换业务对象并复用输入连接，还需应用自身的身份信息。

运行时在安装前记录意图，使用前和清理时核对键盘选择，结束后检查原默认输入法及临时组件的启用状态。若用户中途切换键盘，会保留新选择并报告冲突。单次命令结束时清理本次安装。Python 的 `with connect_device(...) as phone:` 或 JSONL 的 `--serve` 可复用已验证且未启用的临时 APK，每次仍需重新确认用户、焦点和凭据。正常关闭会话时只移除本会话安装的包。

进程中断时，下一次绑定输入会检查临时安装的归属。Android 10 及以上仅在用户、APK 内容、安装路径和文件标识吻合，且组件未启用和未选中时，才可重新接管清理。无法确认时保留现场并返回错误。输入已经确认而恢复键盘失败时，回执保留 `executed=true`，不能仅凭恢复错误重发。CLI 在关闭 stdin 后清理失败时，向 stderr 报错并以非零状态退出。

若设备已有同包名、不同 APK，会返回 `IME_PACKAGE_CONFLICT`。该组件无网络权限，其控制广播需要 Android 的 `DUMP` 权限。Android 6–9 的旧式输入法命令仅在可确认的单用户主用户环境使用。重建专用组件可用 JDK 17 和 Android SDK 35 执行 `python scripts/build_bound_input.py <SDK目录>`，重建会生成新的签名及 APK 哈希。

### 错误处理

错误对象包含 `code`、`message`、`retryable` 和 `details`。`retryable` 表示原因可能恢复。决定下一步时还须检查 `executed` 和 `steps`。跟踪记录包含实际点击位置、滑动起止点或输入字符数。

| 错误码 | Agent 的后续动作 |
| --- | --- |
| `WINDOW_IDENTITY_UNAVAILABLE`、`DISPLAY_UNAVAILABLE` | 无法确认当前用户、窗口或主显示屏时停止依赖相应身份的写入 |
| `STALE_SNAPSHOT`、`INVALID_REFERENCE`、`USER_CHANGED` | 检查当前用户，重新获取页面和目标，不沿用旧引用 |
| `OPERATION_IN_DOUBT`、`OPERATION_COMMIT_FAILED` | 先核对实际效果，禁止换 ID 盲目重发 |
| `OPERATION_NOT_FOUND`、`OPERATION_JOURNAL_ERROR`、`OPERATION_CONFLICT` | 检查 ADB 服务、序列号、产物目录和原参数，保留历史数据库 |
| `DEVICE_REBIND_REQUIRED`、`DEVICE_MISMATCH` | 复查连接目标，显式指定序列号或无线地址重新绑定并观察 |
| `ADB_NOT_FOUND`、`DEVICE_DISCONNECTED`、`DEVICE_UNAUTHORIZED`、`WIRELESS_CONNECT_FAILED` | 检查 Platform-Tools、目标序列号、设备授权或无线配对状态，再绑定设备 |
| `DEVICE_BUSY`、`UI_UNAVAILABLE`、`UI_INVALID_HIERARCHY` | 等待当前动作结束，或检查设备上的 UI 服务，再读取页面 |
| `PAGE_LOADING`、`PAGE_UNSTABLE`、`PAGE_CHANGED`、`WAIT_TIMEOUT` | 检查最近观察，重新等待或定位目标 |
| `ELEMENT_NOT_FOUND`、`AMBIGUOUS_TARGET`、`ELEMENT_DISABLED`、`OUT_OF_BOUNDS` | 根据候选、当前控件状态或最新屏幕尺寸调整请求 |
| `NO_FOCUSED_EDITOR`、`NOT_EDITABLE`、`IME_UNAVAILABLE`、`IME_INPUT_FAILED` | 重新检查目标编辑器、键盘与已输入内容 |
| `IME_RESTORE_FAILED`、`EDITOR_WINDOW_CHANGED` | 检查键盘选择、临时组件启用情况、窗口身份和实际字段值，不自动重发 |
| `TEXT_NOT_VERIFIED`、`UI_RPC_ERROR` | 检查写入回执与目标字段的实际内容，确认后再执行发送等后续动作 |
| `ADB_TIMEOUT`、`ADB_RECEIPT_LOST`、`NO_CONFIRMATION`、`POSTCONDITION_TIMEOUT` | 检查回执、页面与截图，分别判断命令是否送达、请求的效果是否已经出现 |
| `FRAME_UNAVAILABLE`、`ARTIFACT_ERROR` | 检查目录、截图或录屏文件的完整性。帧不可用时重新截图 |
| `RECORDING_FINALIZE_FAILED`、`RECORDING_CLEANUP_FAILED` | 检查设备连接、错误详情和 stderr 中的路径，确认录像已取回再清理 |
| `EDITOR_IDENTITY_UNAVAILABLE`、`EDITOR_SCOPE_UNSUPPORTED` | 重新观察并匹配能确认焦点和归属的原生编辑器，检查设备是否支持按该范围派发 |
| `EDITOR_IDENTITY_UNCONFIRMED` | 无法核实目标编辑器时，检查 `executed`、当前页面与可用的 `postcondition.editor_scope_confirmed` |
| `IME_PACKAGE_CONFLICT` | 当前用户已安装同名但内容不同或无法核验的输入组件，检查包的来源 |
| `SCROLL_END`、`SCROLL_LIMIT` | 查看最后一屏和滚动次数，确认目标容器、方向及剩余范围 |
| `USER_UNAVAILABLE`、`LINK_UNRESOLVED` | 检查当前 Android 用户和目标链接的应用处理器 |
| `VISION_REQUIRED`、`OCR_UNAVAILABLE`、`OCR_INVALID`、`VISION_INVALID` | 检查视觉请求、识别框和识别器详情。视觉提供器的返回值须符合 `VisionTarget` 接口 |

`expect.attributes` 可传 `{"selector":{"resource_id":"demo:id/toggle"},"values":{"checked":true}}`。`expect.count` 可传 `{"selector":{"resource_id":"demo:id/row"},"equals":3}`，只计算焦点应用可见树中的原生匹配。

仅 `set_text` 和 `input_text` 接受 `expect.editor`。前者只接受与整段写入值一致的 `text`。指定目标的 `input_text` 还可传成对的 `selection_start` 和 `selection_end`，按 UTF-16 码元计数。应用自动格式化后，以最新字段值核验。仅当该值与输入连接采样相同时采用对应的选区。`text_verification.matched` 表示字段匹配，任务结果仍以最终 `status` 和后置条件为准。

## 感知与执行

同一轮等待或验证内，若视觉提供器明确返回 `None`，且连接代次、前台、控件、查询及画面均未变化，可在 4 秒内复用这次未命中。异常、低置信度或歧义不会作为未命中缓存。运行时在继续截图、OCR 和视觉调用前检查剩余时间，已在进行的外部调用仍受各自的超时设置约束。

页面摘要的 `fingerprint_version:2` 将可见控件与其父节点的关系计入指纹，跨版本保存的指纹应按版本分别比较。判断 `expect.changed` 和基于控件树的消失条件时，空树或缺少前台节点会触发复读，直到取得证据或超时。已能从前后台组件识别出的 Activity 或包切换也可作为页面变化证据。

使用截图点选重复按钮时，可用 `frame_guard={"resource_id":"com.example:id/open","within":{"resource_id":"com.example:id/card","contains_text":"商品 A"}}` 要求触点落在指定卡片内的唯一控件上。只有视觉按钮时可只传 `within`。没有局部锚点时，`get_screen(strict_page=True)` 可把活动窗口树与截图绑定。派发前会在最后一次全窗口读取中，复查指定的原生目标和容器或严格模式的活动窗口指纹。无法对应或页面已变化时重新截图。

查找未暴露在树中的文字时，如果前台有进度条且没有已知目标范围，Skill 会在两次结构与前台像素一致后尝试 OCR。目标区域有独立锚点时，仍可在该区域稳定后直接识别。`loading` 表示单次观测看到了进度条。会话内按图像像素、范围与屏幕尺寸保留最近两条 OCR 结果，区域内容或位置变化后重新识别。

重复列表项用 `within` 限定祖先容器，可加 `contains_text` 识别卡片标题。通过 `hint` 命中卡片中的原生标签后，Python 元素句柄补充资源 ID 时仍保留匹配的标签和容器条件。若父卡片的触点被独立按钮占据，应直接指定预期控件。`scroll_to` 会检查目标是否位于指定容器内并可见，避免误用其他窗口或键盘下的同名条目。定位示例见 [SKILL.md](SKILL.md)。

ADB shell 默认使用设备绑定的 adbutils 客户端。设置 `PHONE_AUTOMATION_SHELL_TRANSPORT=cli` 可选择 Platform-Tools 命令行执行，便于对照和适配自定义 ADB 环境。可见动作遇到回执丢失时保留 `steps` 和 `executed`。

用 `--artifacts`、Python 的 `artifacts=` 或 `PHONE_AUTOMATION_ARTIFACTS` 指定产物目录。普通任务默认使用 `artifacts` 子目录。从工作区根或 Skill 内直接调用时，默认落在工作区的 `phone-automation-manual/artifacts`。JPEG 预览默认比例 0.5、质量 80。复用缓存前会核对内容，重新截图可原子替换已损坏的图片或元数据。同一产物目录中的后续进程可使用原 `frame`，仍需通过设备、窗口和画面检查。

| 当次观察 | 调度行为 |
| --- | --- |
| 原生控件唯一、可见且有有效边界 | 直接返回 UIAutomator2 元素。控件 ID、类型、文本、无障碍描述可以组合 |
| 页面加载或结构持续变化 | 在有限时间内复读控件树。找到目标立即返回，持续未稳定则返回可重试的页面状态 |
| 控件树连续为空，或稳定页面缺少标签 | 捕获同方向的截图，运行本地 OCR。有原生锚点时优先裁剪其边界，并将识别框还原为整屏像素坐标 |
| 同一标签匹配多个位置 | 返回 `AMBIGUOUS_TARGET` 和候选控件 |
| 断连、授权丢失、UI RPC 失败、XML 损坏 | 返回对应错误及可重试信息 |
| OCR 无法确定目标 | 返回包含任务、截图、尺寸与候选元素的 `VISION_REQUIRED`，或调用已注入的视觉提供器 |

OCR 提供文字和坐标。资源 ID、控件类型、无障碍描述等约束须由原生节点提供。自动定位后会在原搜索范围内复查目标是否唯一、原生锚点是否仍在、触点是否被遮挡。范围内其他位置出现同名目标时，即使触点像素未变也可能拒绝操作。识别框必须位于屏内。核验超时后检查原回执，运行时不会为核验而重发点击或文字。

默认 `RapidOcr` 接受置信度至少 0.70 的文本行。自定义 OCR 实现 `OcrEngine.recognize(screen, region)` 并返回整屏坐标。视觉适配器实现 `VisionProvider.locate(request)`，从 `request.screen.png` 和 `request.task` 读取输入，返回 `VisionTarget(description, bounds, confidence)` 或 `None`。运行时接受置信度至少 0.80 且边界完全位于屏内的结果。通过 `connect_device(ocr=..., vision=...)` 注入实现。项目未配置外部模型服务。

按容器找自绘文字时，识别区域限制在容器与可见视口的交集。局部 OCR 默认检测短边为 736 像素。可用 `phone-automation --serve --fast-region-ocr`，或在 Python 中从 `phone_automation.ocr` 导入 `RapidOcr` 并传 `connect_device(ocr=RapidOcr(fast_regions=True))`，先按 384 像素识别局部。目标缺失或唯一命中置信度低于 0.90 时，在同一帧以常规分辨率复核。多个命中仍视为歧义。两种模式都以原屏像素返回边界，全屏 OCR 使用 736。切换前可用实际页面的小字、密集列表和同名按钮验证定位效果。

## 工程结构与测试

```text
phone-automation/
  SKILL.md                     Agent 调用说明与错误处理
  README.md / pyproject.toml   安装与构建入口
  src/phone_automation/
    adb.py                     连接、设备信息、截图、按键与输入法
    bound_input.py             为指定编辑器准备输入连接、提交及恢复输入法
    editor_popup.py            可选的拼写建议弹窗识别与原窗口恢复
    app_query.py               推送 DEX 并返回应用名与包名
    frames.py / recording.py   帧绑定与点击校验、录屏和文件核验
    uiautomator.py             只读 UIAutomator2 客户端及 XML 解析
    ocr.py / vision.py         本地识别和可替换提供器接口
    perception.py / models.py  调度、匹配、页面和统一元素描述
    runtime.py / actions.py    执行、公开 Python API
    verification.py            统一核对最终页面、文字与属性
    diagnostics.py             紧凑错误投影和视觉交接
    snapshots.py / journal.py  快照与引用、增量合并、持久化操作回执
    recovery.py                观察与传输的超时控制、只读恢复
    contract.py / cli.py       请求 Schema 与 JSON/JSONL 接口
    errors.py                  结构化错误与跟踪上下文
  assets/                      包查询 DEX、编辑器输入法 APK 及对应 Android 源码
  scripts/                     应用查询、组件重建、实机验证和基准脚本
  tests/                       离线回归与实机验收脚本
    fixture/                   无网络权限的测试 APK、源码和重建脚本
  verification/                本次实机记录和前后截图
```

安装测试依赖后，离线回归和模拟反馈基准无需手机。

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[test]"
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe scripts/benchmark_feedback.py
```

以下命令会临时安装测试 App 并操作指定设备的主显示屏。请使用空闲、已解锁的测试手机，将 `USB_SERIAL` 替换为实际序列号。完整验收的录屏检查需要 `ffmpeg` 和 `ffprobe`。输入基准请使用未预装同名输入组件的设备。

```powershell
.\.venv\Scripts\python.exe tests/accept_device.py --serial USB_SERIAL --output artifacts/acceptance.json
.\.venv\Scripts\python.exe scripts/check_editor_popup.py --serial USB_SERIAL --output artifacts/popups.json
.\.venv\Scripts\python.exe scripts/benchmark_noop.py --serial USB_SERIAL --samples 20 --output artifacts/noop.json
.\.venv\Scripts\python.exe scripts/benchmark_wait.py --serial USB_SERIAL --samples 6 --timeout 0.6 --output artifacts/wait.json
.\.venv\Scripts\python.exe scripts/benchmark_device.py --serial USB_SERIAL --mode refs --samples 20 --output artifacts/refs.json
.\.venv\Scripts\python.exe scripts/benchmark_input.py --serial USB_SERIAL --samples 7 --output artifacts/input.json
```

- [弹窗检查](scripts/check_editor_popup.py) 对连续替换后的字段做原生回读，并检查同 ID 请求是否只返回回执。
- [开关基准](scripts/benchmark_noop.py) 对比已满足状态的默认读取与 `recheck`，同时确认应用计数器没有增加。
- [等待基准](scripts/benchmark_wait.py) 分别对缺失的原生目标和指定容器内的目标计时，记录连接代次变化，并确认下一次读取仍可用。

运行后检查清理结果。测试 APK 可直接使用，重建时用 JDK 17、Android SDK Platform 35 和 Build-Tools 35.0.0 执行 `python tests/fixture/build.py <SDK目录>`。
