# Phone Automation 发布文案

## GitHub 仓库介绍

**中文简介**

给 Computer Agent 用的 Android 自动化 Skill，结合 ADB、UIAutomator2 和本地 OCR，执行操作后回读页面确认结果。

**English description**

Android automation skill for computer agents with ADB, UIAutomator2, local OCR, and verified actions.

**一句话转发**

让 Agent 用 JSON 操作 Android 手机。能从控件树找按钮，也能识别 Canvas 上的文字，还会回读页面验证点按和输入的结果。

## 开发者社区首发

**标题**

用 Phone Automation v0.1.0 读取 Android 页面并核验点击结果

**正文**

在测试 App 里，我用 Canvas 画了一个 `ORBIT`。肉眼能看到它，控件树却读不到这几个字。这个例子适合检验手机自动化的两步能力。先找到要点的位置，再确认点按让页面进入预期状态。

Phone Automation 优先用 UIAutomator2 读原生控件。遇到这个 Canvas 时，它用本地 OCR 找到 `ORBIT`，通过 ADB 点击，再回读页面是否出现 `Canvas pressed`。如果画面和窗口已经变化，带 `frame` 的坐标点击还可以在派发前复核。

项目提供 Python API、JSON 命令行和可复用设备连接的 JSONL 会话。在自己的 Android 测试机上，可以用附带的 APK 复现实机演示。欢迎分享控件树缺字段、页面有重复卡片或编辑器焦点切换时遇到的问题，附上脱敏的请求与回包就能帮我定位。

[GitHub 项目与安装说明](https://github.com/Moon-Lt/phone-automation)

## B 站

**视频标题**

控件树里没有这行字，AI 怎么点到它？

**简介**

我做了一个 Android 自动化 Skill，让 Computer Agent 通过 ADB 读取、点击、输入和滚动。视频里用测试 App 演示一次完整操作。UIAutomator2 里没有 `ORBIT` 文字，RapidOCR 在本地截图上找到它，最后用 `Canvas pressed` 确认点击效果。仓库附 Python、JSON 接口和实机验收材料。

[项目仓库](https://github.com/Moon-Lt/phone-automation)

**封面字**

控件树里没有这行字

**60 秒口播与画面**

| 时长 | 画面 | 口播 |
| --- | --- | --- |
| 0–8 秒 | 测试 App 上的 `ORBIT` | 这个词我能看见，但 Android 的控件树里找不到它。自动化要怎么点？ |
| 8–20 秒 | 展开控件树，对照画布区域 | 普通按钮先用 UIAutomator2 读。这个词画在 Canvas 上，树里只有它的容器。 |
| 20–38 秒 | 叠加 OCR 命中框，突出坐标 | 我让本地 OCR 从截图里找到 `ORBIT`，把找到的位置交给 ADB。 |
| 38–50 秒 | 对照 `Ready` 与 `Canvas pressed` | 这一步还要检查结果。页面回读到 `Canvas pressed`，这次点击才算验证通过。 |
| 50–60 秒 | 展示 GitHub README 和示例请求 | 我把这套接口做成了 Phone Automation，Python 和 JSON 都能调用。仓库里有测试 APK，可以自己复现。 |

**置顶评论**

想试的朋友可以从 README 的 `list_devices` 开始，接上已授权 USB 调试的 Android 手机。视频里的 Canvas 页面来自仓库内的测试 APK。

[仓库和实机记录](https://github.com/Moon-Lt/phone-automation)

## 抖音

**标题**

让 AI 点到安卓控件树里没有的字

**30 秒口播**

屏幕上这个 `ORBIT`，在 Android 控件树里搜不到，因为它是画出来的。于是我让 Agent 先读控件，再用本地 OCR 扫截图，找到它的位置。点完还要看结果。屏幕从 `Ready` 变成 `Canvas pressed`，才知道点到了。这个项目叫 Phone Automation，用 Python 或 JSON 就能接入。

**发布配文**

用自带测试 App 做一次 Android 实机演示。识字、点击、回读页面。GitHub 搜 `Moon-Lt/phone-automation`。 #安卓自动化 #ADB #AIAgent

## 小红书

**标题**

我给 AI Agent 做了个安卓操作工具

**正文**

做手机自动化时，我遇到一个很直观的问题。屏幕上有字，控件树里却没有。于是我在测试 App 上画了个 `ORBIT`，让 Agent 用两种方式判断它在哪。

有原生控件时先按 ID、文字或容器查。遇到自绘画面就用本地 OCR，拿到文字框再点。点完还会读一遍页面。我在这次 USB 实机演示里看到状态从 `Ready` 变成了 `Canvas pressed`。

封装成工具后，查询应用包名、点按、输入和滚动都可以从 Python 或 JSON 调用。想试的话准备一台开启 USB 调试的安卓测试机，在 GitHub 搜 `Moon-Lt/phone-automation`，README 里有第一条命令和测试 APK。

**配图顺序**

第一页放操作前后对照。第二页放 `ORBIT` 的 OCR 框与坐标。第三页放一条 `list_devices` 请求和返回的设备状态。

## English launch post

I built Phone Automation so computer agents can inspect and operate an Android device over ADB. It reads UIAutomator2 controls, runs local OCR when the native tree has no text target, and can verify the resulting page or field after an action.

In the device demo, the test app draws `ORBIT` on a Canvas. The agent locates the word from a screenshot, taps it, and checks for `Canvas pressed`. The repo includes the fixture APK and exposes the same runtime through Python, JSON, and JSONL.

[GitHub repository](https://github.com/Moon-Lt/phone-automation)

## 演示素材

- 开场展示测试 App 的 `ORBIT`，结尾用 `Ready` 和 `Canvas pressed` 的原始画面对照。[操作前](../verification/real-device-before.png) · [操作后](../verification/real-device-after.png)
- 技术长文可引用脱敏日志中的 OCR 坐标、ADB 回执与状态核验。[实机报告](../verification/ACCEPTANCE.md)
