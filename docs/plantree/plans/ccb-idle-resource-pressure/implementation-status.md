# Native-pane hibernation implementation status

Updated 2026-12-30. Worktree branch `work/native-residency-migration` is based
on 8.8.1 candidate `b2997ddb7`.

- **Interrupted wake recovery** — On Linux tmux, a terminal-backed Codex
  Agent without a managed app-server can return to its retained screen after
  an interrupted wake, when the prior execution is proven gone and the
  original session checkpoint is unchanged. Ordinary startup leaves an
  unverifiable legacy wake blocked and opens the remaining workspace.
  A one-time, operator-authorized recovery for a single legacy Codex Agent
  can restore its original session when both the old process and writer
  have been excluded. If ownership is uncertain, the Agent stays blocked;
  recovery does not reset the conversation or resubmit work.
  Linux verification: 453 focused pytest cases passed for interrupted and
  legacy wake recovery. A live restore reopened the original Codex session,
  but a paused-goal question blocked keyboard handoff. A running process
  or `idle` status alone does not prove interactive readiness.
  An authenticated human keyboard handoff no longer depends on recognizing
  a menu or composer. Task dispatch still requires a ready editor, and a
  changed checkpoint still fences automatic recovery. The original session
  was restored live, including its intervening aborted turn. A one-use
  invocation override suppressed the goal prompt without changing the
  saved goal or submitting work. The wake completed to `resident`; the
  deployed candidate passed 254 focused PTY tests, with one skip.
  The next candidate distinguishes active wake, verified user wait, timeout,
  blocked proof, and a confirmed failed wake. Named restart of a proven
  sleeping native pane now queues its ordinary same-session wake. A private
  Codex/tmux run returned to resident with the same pane, relay and checkpoint
  and no additional model call. Live generation 42 was deployed with a
  graceful stop and accepted named restart for the original session. The
  actual Codex goal dialog reappeared without changing the saved checkpoint.
  The deployed sidebar then showed the actual timeout rather than an
  indefinite wake; the unresolved dialog retained its receipt and fence.

- **Native Pi and OMP typing wake** — Live named restarts showed different
  outcomes: OMP published the original editor with an unsent draft; Pi's
  editor started but the generic checkpoint comparison rejected its
  message-free journal after Pi appended startup metadata. Both native
  relays had keyboard-initiated wake disabled. The candidate uses the Pi
  adapter's verified metadata-only continuation and restores first-typing
  wake through the existing daemon request. Private Linux tmux runs with
  real Pi and OMP passed restart, hibernate, named wake, then keyboard wake
  with the original session and unsent draft. The scoped attached-pane
  Pi, OMP and OpenCode scenarios and 430 focused tests also passed. A
  one-use Pi recovery with a proven retired cohort and pinned journal
  passed 338 focused checks and an isolated forced restart of the actual
  CLI. After authorized generation 43 turnover, the original Pi session
  was restored and passed a live sleep and named wake in the same pane.
  OMP reopened its original session; live sleep was refused to protect
  its unsent draft. The isolated OMP cycle remains the evidence for its
  full sleep and keyboard-wake path.
  A later live four-agent retest passed fresh sleep and named restart/wake
  for Pi (`agent2`) and Codex (`agent4`) in their original sessions.
  Codex `agent1` reopened its original session but timed out at the goal
  confirmation dialog; its wake receipt remained intact. OMP `agent3`
  remained resident because the editor draft correctly vetoed sleep. The
  test used named operations, did not restart the whole project, and left
  `demo` parked.

- **Foreground project opening** — A confirmed interactive tmux attach
  queues one wake for eligible retained Auto agents across project windows.
  Headless starts, explicit On Demand and unverified cold sessions remain
  unchanged. A live transition is not restarted or considered ready. The
  staged candidate passed 235 focused checks. A private real OMP/tmux run
  verified headless reopen stays asleep, foreground reopen wakes the same
  session without typing, and idle sleep still works while attached. In
  the live `ccb-v2` project, generation 44 started with the candidate's
  launcher without replacing the global launcher. Opening the project
  queued wake for all five original sessions. Pi `agent2`, OMP `agent3`,
  Codex `agent4` and OMP `demo` became resident. Codex `agent1` reopened
  the original session and displayed its native paused-goal question;
  editor readiness was not confirmed. No tasks or replies were queued.

- **All-provider retest** — The five native pane fixtures completed on
  Linux tmux. OpenCode's narrow retained-frame check failed once after an
  injected wake failure and passed in two full reruns. The other 16
  Providers stayed resident under Auto and rejected both manual actions.
  The [acceptance matrix](topics/native-pane-hibernation-tests.zh.md)
  records wake times and installed CLI coverage.
- **Transition scheduling** — A native pane's next idle check is bounded
  by its confirmed idle deadline. An explicit wake advances a delayed
  executor key. Native exit and editor confirmation use 250 ms retries
  for up to five seconds after the transition starts, then return to
  backoff. In a real Codex tmux fixture, manual sleep confirmation fell
  from about 7.7 seconds to 4.5–5.0 seconds. The TUI and app-server were
  observed exiting about 4.2 seconds after the request. Across three
  wake cycles, Codex stayed near 1.1 seconds and OpenCode went from a
  median of 3.18 to 3.02 seconds.

- **Current phase** — Real native OMP, Pi and OpenCode TUI sessions have
  been migrated and exercised with private Linux tmux and loopback model
  endpoints. The attached-pane relay is shared by the three launch paths.
  Each provider independently confirms native editor state and transfers
  buffered input as an unsent draft. Older sidecars keep their existing
  detached-pane sleep path until a qualifying project restart.
- **In the worktree** — The tmux prefix followed by uppercase `W` asks the
  current project's daemon to wake the selected sleeping Agent. The same
  coordinator handles panel wake and mailbox demand. An attached terminal
  test wakes the original OMP session and verifies an empty editor, then
  sleeps again and validates a separate wake for `ask`.
- **Legacy OMP frame retention** — Ordinary OMP without the relay snapshots its visible tmux cells
  at the hibernation boundary, including styled blank cells. After its
  original process exits and the native checkpoint is revalidated, a
  short-lived renderer repaints the same pane. The project-private record
  stores the frame. The native test compared cell styles, kept the frame
  across a daemon restart with the same tmux server, and woke the same
  native conversation after rejecting a corrupted checkpoint. The legacy
  project fixture also passed the frame, foreground key, and `ask` checks
  after an awake project stop/start. Both ran with tmux 3.6.
- **Full stop and tmux reconstruction** — The ordinary OMP fixture switched
  from Always to an explicit project Auto setting, reopened the existing
  session, then shut down twice while asleep and rebuilt the private tmux
  namespace. The replacement pane displayed the retained native frame
  without an OMP child. The first wake used the actual tmux shortcut. The
  second used an `ask` and delivered the original context exactly once.
  A corrupt checkpoint refused graceful stop and refused startup until
  repaired. Injecting a write failure after sidecar publication left the
  frame and checkpoint in place. Retrying start completed that rebind.
- **tmux loss with the daemon running** — The ordinary fixture killed its
  private tmux server during a sealed sleep and ran CCB start again. CCB
  repainted the frame with the same launch identity. Panel wake restored
  the original native session. The fixture also verified the temporary
  source OMP config and SQLite credential database were byte-for-byte
  unchanged with unchanged permissions and modification times.
- **Smaller viewport** — A synthetic retained frame rendered in a private
  10-by-5 tmux pane with Unicode clipping, preserved SGR color, and no row
  wrapping or scrolling. The real OMP, Pi and OpenCode fixtures also
  rebuilt their tmux namespaces at a smaller width, compared preserved
  prompt cells and styles, and woke the same session.
- **Concurrent wake** — The ordinary OMP fixture queued two `ask` requests
  with a panel wake between them. OMP reported one new native runtime
  instance and observed the two requests exactly once in FIFO order.
- **Attached OMP** — An ordinary project resumed under Auto with an
  authenticated PTY relay in each eligible pane. OMP still cooperatively
  exits through the Collab admission lock. With tmux attached, the
  fixture kept the pane PID and prior frame after the TUI exited,
  buffered keys including Enter, and installed only the draft after
  exact native reopen. Panel wake and two asks shared one new instance,
  and both asks ran once in FIFO order after the draft cleared. OMP's
  detached upstream service can outlive the TUI. Its ownership and
  resource reclamation remain a separate verification gap.
- **Dedicated OMP worker migration** — `test/omp_legacy_worker_restart_smoke.py`
  migrated both an awake and an already sleeping legacy worker after a
  graceful project stop. The replacement ordinary pane retained the same
  frame with OMP absent until `ask`. Both preserved the native session and
  prior context. The sleeping case verified a damaged receipt refusal,
  start interrupted before sidecar publication, successful retry and a
  subsequent full restart. The config retained its legacy worker setting.
  The synthetic source config and credential database stayed unchanged.
- **Cross-release ordinary OMP** — `test/omp_cross_release_restart_smoke.py`
  seeded real native history using archived CCB source in a subprocess and
  stopped that daemon gracefully before starting the worktree. The full
  round trip passed for 8.7.26 at `288bfee907`, the 8.8.0 release
  source at `de1c1f06f`, and the 8.8.1 candidate at `b2997ddb7`.
  The three ordinary projects also passed through the new attached
  relay, narrower tmux reconstruction and concurrent wake tests.
- **Previously retired OMP workers** — The 8.8.0 and 8.8.1 source daemons
  kept the OMP transcript and its launch-scoped native event log after a
  graceful stop. They discarded the worker sleep record and had no handoff
  receipt. The event identifies the original managed transcript even when
  the sidecar lacks a direct session ID. Under Auto, the start flow can
  reopen that exact transcript in the ordinary pane, then sleep and wake
  through the new coordinator. An 8.8.1 resident worker passed this
  round trip. A sleeping 8.8.0 worker with a stale mounted runtime row
  reopened the same history after the shutdown report and tmux namespace
  record confirmed retirement. After the existing 90-second recovery window,
  it slept, woke on `ask`, and continued the original conversation.
  Old daemons did not save a terminal frame at shutdown, so the replacement
  starts by rendering its history. The 8.7.26 source did not expose the
  dedicated OMP worker route in this fixture.
- **Ordinary Pi** — `test/pi_native_pane_restart_smoke.py` uses the upstream
  native editor and its persisted history. The first run verified exact
  sleep, renderer, both project and tmux restart, panel and shortcut
  wakes, checkpoint refusal and retry, and continued a real `ask` in the
  original conversation. A subsequent run used Pi's native control
  endpoint for prompt submission. Two asks stayed out of an unsent draft,
  ran once each in FIFO order after the editor cleared, and refused sleep
  while the response was being generated. A panel wake between two queued
  asks produced a single native runtime instance and both jobs completed.
  Pausing wake confirmation after the replacement editor started exposed
  a rejection of Pi's native `draft_pending` reason. Wake now confirms the
  exact session with the draft present. A panel action and two asks shared
  one restart, and the asks reached the original session in order only after
  the draft was cleared. After tmux loss, the fixture resized the replacement
  window before repainting and verified prompt text and styles in the narrower
  pane, then woke the same session. With an accelerated idle threshold, Auto
  put the narrow pane to sleep and the verified Provider process tree exited.
  A panel wake then restored the same session.
- **Attached Pi and failure recovery** — The real terminal stayed attached
  across Auto sleep and kept its pane PID. While parked, typed text blocked
  graceful project stop. A failed wake preserved the text and restored the
  sealed frame. The fixture typed again after the replacement editor
  started and before the daemon confirmed it. The relay delivered the
  merged draft without Enter. Two asks then ran once in FIFO order after
  the draft was cleared. The fixture also verified a sleeping relay
  reconstructed after project stop, a broken tmux namespace, and exit of
  the parked relay itself while no draft was pending.
- **Dedicated Pi workers** — `test/pi_legacy_worker_restart_smoke.py` ran
  the native-terminal and RPC mailbox routes with resident and sleeping
  predecessors. Config Control saved Auto for the unchanged Agent and
  rejected changing the same Agent while transferring. The handoff
  preserved workspace, session ID and history. A native terminal kept its
  frame. The mailbox route started with an empty sleeping pane and showed
  the original conversation at wake. A real `ask` completed once in each
  migrated session and another full stop/start stayed on the ordinary route.
  Corrupt checkpoints and interruptions before sidecar publication and
  before guard retirement were also tested. A retry that reused the
  newly published parked pane previously left the old guard and handoff
  receipt in place. The start flow now verifies the published pane and
  completes that handoff. All four variants passed after this change.
  The synthetic source Pi settings and auth remained unchanged.
- **Codex native integration** — Tested 0.175.0 with both the managed
  app-server and the local TUI used when native permission flags prevent
  remote resume. The pane relay reads the selected thread from the native
  terminal title. CCB verifies the full ID and the private rollout before
  it checkpoints history. When the app-server retains additional threads,
  only idle threads with no persisted path are compatible with sleep. The
  local path uses completed rollout turns and the native composer. Switching
  the TUI with `/new` caused the previous session's sleep request to be refused. The
  old ordinary pane and the resident and sleeping workers all restored
  the same thread. Each worker variant completed an `ask` in its original
  history, then passed another sleep and wake on the ordinary path. A
  zombie left after stopping the old app-server no longer holds its
  generation record.
- **Codex foreground wake latency** — The local preview reproduced a
  pane stuck waking after the TUI and app-server had already launched.
  Codex can retain an exited Git child or run a Git startup helper after
  the original editor is ready. Wake authenticates the pane processes,
  session and editor without waiting for those helpers. Sleep still
  requires no live helper children. Native wake confirmation polls at
  most 0.5 seconds apart when the executor is available. The Linux
  tmux fixture retained an exited child in the app-server child list
  and verified the original unsent editor and FIFO ask dispatch.
- **Claude native integration** — Tested 2.1.337 with native lifecycle
  hooks scoped to each CCB-owned pane launch and exact transcript resume.
  An ordinary sidecar without a recorded session ID can use a unique
  matching transcript from its private home and workspace. The old
  ordinary pane and the resident and sleeping SDK workers opened the
  same native session and continued its history.
- **Codex and Claude fixtures** — `test/frontend_native_pane_restart_smoke.py`
  uses the installed CLIs, a private Linux tmux namespace, isolated Provider
  homes and loopback model endpoints. The ordinary cases cover Auto sleep
  with a client attached, native process exit and retained frame, active
  turn and draft refusal, draft restoration without submission, and two
  FIFO asks sharing a wake. The attached Codex and Claude panes start
  waking on the first typed text and restore it as an unsent draft. A PTY
  test also checks draft retention after a refused wake. The fixture checks one persisted native
  user turn per job, with the original conversation in the model request.
  It also covers a sleeping project's full stop/start, rejecting and
  retrying a corrupt checkpoint, reconstructing tmux, and `prefix W` wake.
  Both ordinary cases passed with projects started and stopped by the
  archived 8.8.0 source (`de1c1f06f`) and 8.8.1 candidate
  (`b2997ddb7`). The 8.8.0 Codex project reopened its native history
  before the existing 90-second recovery window elapsed. The fixture
  verified sleep and dispatch after the daemon promoted the Agent to idle.
- **OpenCode native integration** — The 1.19.6 TUI plugin uses the native
  prompt, reports the editor state through a private Unix socket, and refuses
  to close over a draft, dialog, active turn or recent input. CCB proves the
  peer belongs to the pane and builds the checkpoint from a private snapshot
  of the managed SQLite database. Exact reopen uses the native session ID.
  `test/opencode_native_pane_restart_smoke.py` verified Config Control's Auto
  setting, an ordinary project's full stop/start, frame retention across a
  sleeping stop/start and a missing tmux server, shortcut wake, automatic
  idle sleep, panel wake, draft and busy refusal, and a rejected corrupt
  checkpoint. Panel wake and two real `ask` requests shared one OpenCode
  process. Both jobs completed once in FIFO order. An injected nonzero
  exit during wake repainted the sealed frame and allowed the next wake
  to restore the same session. The fixture also verified reattachment with
  the old active pane id cleared by the health monitor. Synthetic source
  settings and auth remained unchanged.
- **OpenCode ACP workers** — The same fixture with `--worker` and
  `--resident-worker` migrated an asleep and a resident ACP worker. CCB
  verified the old guard's replay revision and independently recorded the
  exact persisted OpenCode history before starting the ordinary TUI route.
  It kept the retired worker's guard until the new pane and sidecar were
  published. A mismatched guard refused publication and the corrected
  receipt retried. The previous mailbox pane had no native frame, so the new
  pane stayed blank until waking the original conversation.
- **OpenCode probe** — `test/opencode_native_pane_probe.py` independently
  verified the 1.19.6 TUI plugin's composer and dialog state, native exit, and
  exact reopen. The server's idle status alone did not expose the draft.
- **Restart finding** — One real OMP restart read an exact binding after
  shutdown but the new sidecar showed `fresh_restore_disabled`. The worktree
  prevents background reflow before a start policy exists. The regression
  test calls the reflow entry directly. The failed OMP trial did not trace
  which caller requested the cold launch.
- **Project isolation** — `test/native_pane_projects_smoke.py` runs two
  project daemons with the same Agent names in one isolated Linux namespace.
  Ordinary OMP, Pi and OpenCode each passed separate migration and sleep
  checks, one local `ask` wake per project, and context isolation. The two
  checkpoints, tmux sockets, session IDs and editor endpoints were
  project-specific.
- **Remaining scope** — Cross-release ordinary migration for Pi and
  OpenCode, historical managed workers stopped by older releases without a
  handoff record, remote OpenCode, custom editor keybindings, Claude with
  disabled hooks, and non-Linux backends need separate evidence. The
  Codex and Claude native paths currently require an identified durable
  session. The other 16 built-in Providers remain outside this validation.
  Text buffered by the relay is process-local. Recovery of this text after
  abrupt loss of the relay or host remains unverified.
- **Regression checks** — 171 focused draft guard, FIFO and Codex composer
  tests passed. Following the Pi wake fix, 470 targeted tests passed.
  The OMP migration, launch and configuration selection passed 684 tests and
  skipped two with isolated source HOME and cache. A wider isolated run
  passed 1,419 tests and skipped two.
  Two Codex heartbeat tests keep their fixture jobs in `accepted` and
  fail the same way at the base. A separate Claude worker cancellation run
  timed out waiting for an interrupt acknowledgment; the same case passed
  in the wider run. A subsequent real-CLI validation round passed the
  attached OMP, Pi and OpenCode scenarios and the Pi and OpenCode worker
  variants. A broader pytest run passed 1,371 tests with two skips, the
  same two Codex heartbeat failures, and one worker handoff timing failure
  that passed on an isolated rerun at both the base and worktree. The
  final focused selection of residency, startup, frame and draft tests
  passed all 758 cases in isolation. After Codex and Claude integration the
  wider selection passed 1,625 tests and skipped two with the two known
  heartbeat failures excluded. The intermittent Claude worker cancellation
  test passed again on a standalone rerun.
- **Acceptance** — [21-provider matrix](topics/native-pane-hibernation-tests.zh.md)
  and [8.8.1 evidence](evidence/native-pane-hibernation-baseline-20261229.zh.md).
