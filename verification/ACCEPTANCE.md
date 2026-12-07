# Android 实机验收记录

## v0.2.0

2026 年 12 月 7 日，Windows 主机通过 USB 连接一台小米 M2012K11AC（Android 12、SDK 32、1080 × 2400）。本次使用 UIAutomator2 3.9.0、RapidOCR ONNX Runtime 1.4.4 和 ONNX Runtime 1.32.0。在新测试 APK 上，13 项主检查全部通过，另通过离线 WebView 和外部视觉请求交接检查。

| 场景 | 回读证据 |
| --- | --- |
| 幂等开关 | 按“开、开、关”调用三次。测试 App 独立记录的状态变化次数依次为 1、1、2。第二次回执为 `verified`、`executed:false`。 |
| OCR 与录屏 | OCR 从无原生文字的 Canvas 读到 `ORBIT`，用同一原图的 `frame` 在 (542, 523) 点击，界面由 `Ready` 变为 `Canvas pressed`。导出的 MP4 为 1080 × 2400、4.476 秒、121 帧、零条音轨。解码 0.293 秒与 3.484 秒的状态文字区域，分别与点击前后截图吻合。同一 ID 再次停止取得相同文件。 |
| 应用自动格式化 | Agent 输入 `1234`，测试 App 将其显示为 `12-34`。字段核验和随后独立定位均读到格式化后的值。 |

本轮完整离线套件共 236 项通过，涵盖过期 OCR 凭据、录屏中断与文件截断、开关零次或一次派发等情况。真机范围为上述一台 USB 设备。测试结束后已移除测试 App 并核对输入法恢复。可从仓库运行 `tests/accept_device.py`，生成本次运行的 JSON、截图和视频；电脑需安装 FFmpeg 的 `ffmpeg` 与 `ffprobe`。

## v0.1.0

2026 年 11 月 21 日，在 Windows 主机上通过 USB 对一台小米 M2012K11AC 运行了 `tests/accept_device.py`。手机运行 Android 12（SDK 32），竖屏分辨率为 1080 × 2400。测试使用项目内附的 `dev.phoneautomation.fixture`，该 APK 包含原生控件、自绘 Canvas 及离线 WebView。每项检查的执行证据、跟踪 ID、依赖版本、APK 哈希与运行时间见 [脱敏 JSON](real-device.json)。

| 验收项 | 实机观察 | 结果 |
| --- | --- | --- |
| 1. 连接手机 | ADB 按序列号选中物理设备，并检查模拟器系统属性 | 通过 |
| 2. 读取设备信息 | 读出厂商、型号、Android 版本、SDK 和当前屏幕尺寸 | 通过 |
| 3. 获取 UI Hierarchy | 测试 Activity 的 XML 中存在带 ID 的原生按钮 | 通过 |
| 4. 原生定位并点击 | 以资源 ID 加文字定位 `Start`，点击后状态变为 `Ready`，定位路径只有 UIAutomator2 | 通过 |
| 5. 元素输入 | 定位 EditText，输入 `自动化 QA42`，核验编辑器内容和原输入法恢复，再通过 ADB 追加 ` 123` | 通过 |
| 6. 滑动屏幕 | 从原生滚动容器的实际边界生成滑动，前后可见行集合发生变化 | 通过 |
| 7. OCR 自动回退 | 控件树中找不到 `ORBIT` 的文字或描述，连续观察稳定后转入 OCR | 通过 |
| 8. OCR 文字与坐标 | 全屏 OCR 找到 `ORBIT`，以 `board` 资源 ID 限定区域后再次识别，保留控件原始边界和文字命中框 | 通过 |
| 9. ADB 执行与回执 | 独立的 JSONL Agent 进程通过统一接口点击识别框中心，回执记录一次已确认的 `tap` | 通过 |
| 10. 完整反馈闭环 | 同一跟踪 ID 下返回操作前后状态、不同的页面指纹和两张 PNG。回读状态从 `Ready` 变为 `Canvas pressed` | 通过 |

测试 App 只在触点落入画出的单词区域时更改状态。两张原始 PNG 可分别核对操作前的 `Ready` 和操作后的 `Canvas pressed`。[操作前](real-device-before.png) · [操作后](real-device-after.png)

额外验证了两条路径。离线 WebView 的 `Show details` 由 UIAutomator2 定位，点击后读到了 `Web content opened`。对于页面上不存在的图形，Skill 返回了 `VISION_REQUIRED`、任务描述、尺寸和可读取的截图。测试 App 关闭后核验了包的 stopped 状态，并移除了临时测试包，恢复了原输入法和测试前的休眠状态。

本次只有一台 USB 手机，设备的无线调试开关为关闭。无线连接命令、连接错误和多设备选择均有离线回归覆盖，真实 Wi-Fi 链路和多台真机并发尚未实测。外部视觉提供器使用接口测试覆盖，实机验证到截图交接为止。

该次实机验收对应的版本通过了 43 项离线回归，涵盖原生定位、空树和加载态、局部 OCR、目标歧义、过期坐标、输入法绑定与恢复、执行回执丢失、验证超时及 JSON 协议。Skill 入口通过格式校验，当时构建的 Python wheel 可导出 17 种操作的 Schema。

首次实测发现输入法切换完成时编辑器仍可能未绑定。执行层现等待 `mBoundToMethod=true` 再发送文字，回归测试也覆盖了输入广播失败后的键盘恢复。复验使用同一台手机与相同测试条件。
