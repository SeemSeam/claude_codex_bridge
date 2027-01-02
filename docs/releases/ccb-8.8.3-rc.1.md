# ccb-8.8.3-rc.1

Release candidate prepared on January 2, 2027. This is a Linux x86_64 preview published on the dedicated tag `ccb-8.8.3-rc.1`.

## English

- Linux x86_64 preview only. No Windows, macOS, Android or npm artifacts. GitHub Latest remains `v8.7.26`; the default branch and npm stable channel are not changed by this preview.
- Opening a project in a terminal wakes eligible sleeping Auto agents in every window, including agents outside the selected window. Headless startup and idle sleep policy are unchanged.
- Restarting a verified sleeping native pane requests a same-session wake instead of replacing the pane. The sidebar distinguishes waking, waiting for input, timeout and failure.
- Pi accepts verified startup-only journal changes on wake. Native Pi, OMP and OpenCode panes can wake on typing without submitting the buffered draft.
- Manual installation is required for this candidate: `ccb update` accepts stable numeric versions only and cannot install `8.8.3-rc.1`, so the desktop updater keeps tracking the stable channel.
- Limitations carried from the 8.8.2 line: Codex's native paused-goal question stays visible and human-controlled, and an intermittent OpenCode narrow-frame delivery failure is still under investigation.

## 中文

- 仅提供 Linux x86_64 预发行包，不发布 Windows、macOS、Android 或 npm 产物。GitHub 最新稳定版仍为 `v8.7.26`；本预览不改默认分支或 npm 稳定通道。
- 终端打开项目时，各窗口中符合条件的已休眠 Auto Agent 会自动唤醒，不限当前选中的窗口。无界面启动和空闲休眠策略不变。
- 重启已验证的休眠窗格会唤醒原会话，不重建窗格。侧栏区分唤醒中、等待操作、超时和失败。
- Pi 唤醒时允许经过验证的启动元数据变化。Pi、OMP 和 OpenCode 的原生窗格支持键入唤醒，缓冲内容保持为未提交草稿。
- 本候选版本需要手动安装：`ccb update` 仅接受稳定数字版本号，无法安装 `8.8.3-rc.1`，桌面更新器继续跟踪稳定通道。
- 沿承 8.8.2 的已知限制：Codex 原生暂停目标提问保持可见且由人工确认；OpenCode 窄分屏投递的偶发失败仍在排查中。
