# 原生窗格休眠验收矩阵

[设计与落地顺序](native-pane-hibernation.zh.md)。本页覆盖 Linux tmux。

## 夹具分层

| 夹具 | 输入与验证 |
|---|---|
| 配置、状态和并发单测 | 用临时项目覆盖普通历史、worker guard、显式常驻、无历史、归属冲突和错误检查点。断言事务代次、发布顺序、进程身份和队列数量。 |
| 真实原生终端 | 由实际 Provider 程序、真实 tmux 分屏和本地回环模型产生原生会话，在同一个窗格中捕获可见单元和样式、键盘输入、进程出生时间、原生会话 ID、历史修订与模型收到的上下文。 |
| 旧项目停启夹具 | 启动普通 Agent 并完成一轮原生对话，执行正常项目停机，确认旧窗格消失，保留项目状态，再以自动策略重新挂载。身份、历史和上下文校验使用运行时实际生成的证据。基线从 8.8.1 的普通启动路径创建会话，正式兼容验收还需分别用 v8.7.26、8.8.0 和 8.8.1 实际生成状态。 |

集成夹具只访问临时项目、私有 HOME、私有 tmux socket 和本地回环模型。
默认使用仓库的 PID、网络和挂载隔离，复用已有模型脚本。对外只输出布尔结论、
状态、原因码和计数。

## 门槛

| 场景 | 验收 |
|---|---|
| 旧项目迁移 | 普通会话和旧 worker 分别经完整项目停启恢复。同名、同工作区、同原生 ID、同历史。预置上下文标记出现在恢复后的模型请求。覆盖首轮刚结束即停机、持久会话绑定已就绪再停机两种时序。重复启动和半途故障重试只提交一代迁移。 |
| 自动与手动休眠 | 自动跨过空闲阈值和面板触发均能确认原 Provider 进程退出。活跃任务、后台工具、协作输入、草稿和正在粘贴时拒绝休眠。 |
| 原画面与前台 | 睡前与睡后同几何尺寸的原生可见单元及样式一致。验证左右窄分屏、Unicode、tmux 重连和重建、唤醒首屏，状态只在窗格之外显示。快捷键和面板分别唤醒，窗口聚焦及状态读取保持休眠。Codex 和 Claude 的休眠窗格支持直接输入唤醒，唤醒期间的回车不会提交草稿。 |
| 派发 | 单独用 `ask` 唤醒。随后测试两个 `ask` 与手动唤醒并发，确认一次启动、原顺序、每请求一次、每回执一次。恢复前无投递。唤醒期草稿仅交给确认后的原编辑器。 |
| 失败与恢复 | 检查点被改、归属冲突、旧进程未退出、Provider 拒绝恢复和 tmux namespace 丢失时，校验保留的画面、检查点和任务。覆盖唤醒后重新休眠、取消和陈旧进程死亡后重试。 |
| 作用域 | 多项目同名 Agent 各自在自己的私有 socket、Provider home 和会话中运行。项目停启与休眠期间，外部 Provider 配置及认证保持原值。 |

### 首轮

1. 跑现有配置、history、面板、OMP/Pi 终端及 OMP worker 恢复单测。
2. 跑 `test/omp_interactive_residency_smoke.py`，验证已有普通 OMP 路径。
3. 跑 `test/omp_legacy_restart_smoke.py`，验证真实普通会话在完整停启后继承
   自动策略、同会话恢复、面板休眠、tmux 前缀键后按大写 `W` 唤醒和
   `ask` 唤醒。真实普通 OMP 已验证休眠时完整停启和销毁 tmux 后重绘、
   坏检查点修正后重试，以及启动记录写入中途失败后的重接。
4. 跑 `test/omp_legacy_worker_restart_smoke.py`，覆盖已休眠 worker、
   损坏交接记录、写入中断和重复迁移。用 `--resident` 覆盖常驻 worker 的
   正常关停与迁移。
5. 跑 `test/omp_cross_release_restart_smoke.py`，用旧 CCB 源码启动和
   正常关停。已测 v8.7.26、8.8.0 源码 `de1c1f06f`、8.8.1 候选版
   `b2997ddb7`。
6. 跑 `test/pi_native_pane_restart_smoke.py`，验证普通 Pi 的原生会话、
   停启、保帧、两种用户唤醒、坏检查点、草稿与忙碌拒绝、FIFO 和较窄窗格重绘。
7. 跑 `test/pi_legacy_worker_restart_smoke.py`，分别用默认参数、`--resident`、
   `--mailbox` 和 `--mailbox --resident` 覆盖不同旧 worker。夹具使用配置面板
   的保存入口、真实 `ask`、原生会话与 guard 检查，并验证外部配置及认证保持原值。

8. 跑 `test/opencode_native_pane_restart_smoke.py`。默认覆盖普通窗格的项目停启、
   保帧、tmux 重建、前台与面板唤醒、自动休眠、并发唤醒及 FIFO。
   `--worker` 与 `--resident-worker` 覆盖真实 ACP worker 的两种停机状态。

9. `test/native_pane_projects_smoke.py` 默认验证 OMP，`--pi` 和 `--opencode`
   分别验证对应 Provider。两个项目共用隔离的 Linux 命名空间，各自用私有
   tmux、HOME 和回环模型，验证同名 Agent 迁移、各自休眠和各自的 `ask` 唤醒。
10. `test/codex_native_pane_probe.py` 和 `test/claude_native_pane_probe.py`
    验证原生 CLI 的退出、精确恢复及编辑器限制。完整 CCB 链路由
    `test/frontend_native_pane_restart_smoke.py` 验证。
11. `test/omp_cross_release_restart_smoke.py --from=b2997ddb7 --worker --migrate-worker`
    用 8.8.1 候选版正常停掉旧 worker，再由工作树通过旧 launch 的原生事件定位
    会话，验证原画面重新渲染、休眠以及 `ask` 唤醒和续写。另用
    `--from=de1c1f06f --sleeping-worker --migrate-worker --stale-worker-runtime`
    验证 8.8.0 已休眠 worker 在旧 runtime 记录仍显示挂载时，以正常停机报告和
    tmux 销毁记录完成恢复。现有 90 秒恢复观察窗结束后通过了休眠及 `ask` 唤醒。

[首轮基线实测](../evidence/native-pane-hibernation-baseline-20261229.zh.md)
记录 8.8.1 的原始行为。[实现状态](../implementation-status.md)记录后续变更。

仓库根目录使用已有隔离入口运行两个 OMP 夹具。将示例中的 Python 路径换成
本机测试解释器，`PATH` 需要包含 OMP 和 tmux。

```bash
unshare -Urmpfn --mount-proc --propagation private sh -c '
  mount -t tmpfs -o mode=1777,size=512m ccb-worker-fixture /tmp &&
  exec env -i PATH="$PATH" .venv/bin/python test/omp_legacy_restart_smoke.py
'
```

### 逐 Provider 证据

可执行文件一列采用仓库默认启动命令，在本机测试环境的 `PATH` 中检查。
查到命令只说明可进入后续探针。实际验收以隔离项目中的原生会话证据为准。

| Provider | 默认命令 | Linux tmux 证据 |
|---|---|---|
| OMP | `omp` | 8.7.26、8.8.0 和 8.8.1 候选版的普通项目通过迁移。旧 Worker 已有同会话迁移证据。新 PTY 路径通过附着时 Auto 休眠、草稿回填、单次唤醒、FIFO、窄窗格重建和双项目隔离。OMP 自有常驻服务的归属和释放待核。 |
| Pi | `pi` | 已通过原生休眠、项目及 tmux 重建、窄窗格保帧、失败唤醒保留草稿、并发唤醒、FIFO、旧 Worker 四种模式和双项目隔离。正式历史版本待复验。 |
| OpenCode | `opencode` | 1.19.6 本地 TUI 通过普通及 ACP Worker 迁移，附着时 Auto 休眠、窄窗格恢复、失败回退、草稿回填、单次并发唤醒、FIFO 和双项目隔离。正式历史版本和远程 TUI 待验。 |
| Codex | `codex` | 0.175.0 的受管 app-server 和本地 TUI 通过普通窗格迁移。常驻和休眠旧 Worker 均恢复同一 thread、接收 `ask` 并再次休眠和唤醒。通过保帧、草稿和忙碌拒绝、并发唤醒及 FIFO、休眠中停启、tmux 重建和错误检查点重试。8.8.0 和 8.8.1 候选版普通工程的跨版本迁移通过。 |
| Claude | `claude` | 2.1.337 通过普通窗格及常驻和休眠 SDK Worker 迁移。通过原 transcript 恢复、保帧、草稿和忙碌拒绝、并发唤醒及 FIFO、休眠中停启、tmux 重建和错误检查点重试。8.8.0 和 8.8.1 候选版普通工程的跨版本迁移通过。关闭 hooks 的配置待验证。 |
| Gemini | `gemini` | 本机未找到默认命令，原生休眠未接入。 |
| Droid | `droid` | 1.31.0，原生休眠未接入。 |
| AGY | `agy` | 1.1.13，原生休眠未接入。 |
| Kimi | `kimi` | 本机未找到默认命令，原生休眠未接入。 |
| DeepSeek | `deepcode` | 本机未找到默认命令，原生休眠未接入。 |
| DSH | `dsh` | 本机未找到默认命令，原生休眠未接入。 |
| MiMo | `mimo` | 本机未找到默认命令，原生休眠未接入。 |
| Qwen | `qwen` | 本机未找到默认命令，原生休眠未接入。 |
| Qoder | `qodercli` | 1.1.110，原生休眠未接入。 |
| QoderCLI CN | `qoderclicn` | 本机未找到默认命令，原生休眠未接入。 |
| Cursor | `agent` | 2026.07.23-e383d2b，原生休眠未接入。 |
| Copilot | `copilot` | 找到命令，隔离环境中版本查询退出码为 1，原生休眠未接入。 |
| Crush | `crush` | 0.105.0，原生休眠未接入。 |
| Grok | `grok` | 本机未找到默认命令，原生休眠未接入。 |
| Kiro | `kiro-cli` | 2.14.2，原生休眠未接入。 |
| Z.AI | `zai` | 0.3.5，原生休眠未接入。 |

判断全量完成时逐项对照 `lib/provider_core/registry_runtime/builtin_backends.py`。
回环测试证明终端与会话生命周期，真实服务端的会话语义需要单独取得验收结果。

Codex 和 Claude 共用 `test/frontend_native_pane_restart_smoke.py`。默认运行
Claude 普通窗格场景。使用 `--codex` 验证受管 app-server，附加
`--auto-permission` 验证本地 TUI。两者都可使用 `--worker` 和
`--sleeping-worker` 验证两种旧 Worker 状态。使用上面的隔离命令并替换
Python 脚本及其参数。普通窗格可加 `--from=de1c1f06f` 复测 8.8.0，
或加 `--from=b2997ddb7` 复测 8.8.1 候选版。历史版本停掉 Worker
且未留下交接记录的情形需要另测。

在附着的私有 Linux tmux 中，Codex 0.175.0 和 Claude 2.1.337 均通过
直接输入触发唤醒的测试。夹具在唤醒确认期间提交两个并发 `ask`，验证同一
窗格和会话恢复草稿，待草稿清空后按 FIFO 各执行一次。PTY 测试另验证
终端状态报告、聚焦和空回车不触发唤醒，唤醒请求失败时保留原画面和草稿。

本机 8.8.1 预览版复测中，Codex 从键入到原会话草稿可见用时 1.17 秒，
此时 app-server 的 Git 启动进程仍在运行。自动休眠继续检查实际运行的
子进程。回归夹具也验证了退出但尚未回收的 Git 进程不会阻挡休眠。

### 2026-12-30 全表复测

原生适配已接入的五项在当前工作树用真实 CLI、私有 Linux tmux 和回环模型
逐项运行普通窗格夹具。下表计时取自夹具挂接前台终端至确认快捷键已唤醒、
原会话编辑器可用的单次观测。

| Provider | 快捷键到编辑器就绪 | 复测 |
|---|---:|---|
| OMP | 2.39 秒 | 停启迁移、Auto、保帧、失败回退、草稿回填和 FIFO 通过。 |
| Pi | 1.12 秒 | 停启迁移、Auto、保帧、失败回退、草稿回填和 FIFO 通过。 |
| OpenCode | 3.22 秒 | 首次串行运行在窄窗格的失败唤醒后出现画面比较差异。随后两次完整运行通过，画面差异未定位。 |
| Claude | 1.19 秒 | 停启迁移、Auto、保帧、直接打字唤醒、草稿回填和 FIFO 通过。 |
| Codex | 1.24 秒 | 停启迁移、Auto、保帧、直接打字唤醒、草稿回填和 FIFO 通过。 |

OMP、Pi、OpenCode 的普通原生窗格在休眠时缓存输入，使用快捷键、面板或
`ask` 触发唤醒。五项的快捷键都验证了原会话身份。首次并行跑五个夹具时
出现多个 tmux 窗格消失或超时，最终结论采用串行复测。配置、协调器、启动、
面板、PTY 和保帧相关的 346 项回归测试通过。

其他 16 项在同一个隔离项目上逐项检查面板。项目设为 Auto 时均显示
`always`，手动休眠和唤醒都返回 `not_worker`。其中 8 项在测试 PATH 找到
默认命令，8 项缺少默认命令。这个检查覆盖当前面板行为及本机命令，
这些 Provider 的原生迁移与休眠验收尚未达到门槛。
